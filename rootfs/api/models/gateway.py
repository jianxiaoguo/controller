import logging
from django.db import models
from django.conf import settings
from django.shortcuts import get_object_or_404
from django.contrib.auth import get_user_model
from django.db.models import Q

from api.exceptions import ServiceUnavailable
from scheduler import KubeException, KubeHTTPException

from .base import AuditedModel, DEFAULT_HTTP_PORT, DEFAULT_HTTPS_PORT, PTYPE_MAX_LENGTH

User = get_user_model()
logger = logging.getLogger(__name__)

TLS_PROTOCOLS = ("HTTPS", "TLS")
HOSTNAME_PROTOCOLS = TLS_PROTOCOLS + ("HTTP", )


def put_resource(resource, namespace, name, manifest, retries=3):
    """向 K8s 下发资源: 存在则 PATCH, 不存在则 CREATE, 并处理乐观锁 409。

    K8s 的 PATCH 基于 resourceVersion 乐观锁, GET 与 PATCH 之间对象可能被
    并发修改(例如 Istio 会持续回写 Gateway status 导致 resourceVersion 变化),
    此时 PATCH 返回 409 Conflict。旧实现把 get 的任何异常都当作"对象不存在"
    落入 create 分支, 409 也会走 create 且 manifest 中残留 GET 读到的
    resourceVersion, 触发 K8s 500:
    "resourceVersion should not be set on objects to be created"。

    这里改为: 仅 404 时走 create(create 前剔除 version), 409 时重新 GET
    最新 resourceVersion 后重试; 重试耗尽仍冲突则原样抛出, 由调用方
    转换为对用户的错误提示。
    """
    create_manifest = {key: value for key, value in manifest.items() if key != "version"}
    for attempt in range(1, retries + 1):
        try:
            data = resource.get(namespace, name).json()
        except KubeHTTPException as e:
            if e.response.status_code != 404:
                raise
            resource.create(namespace, name, **create_manifest)
            return
        manifest["version"] = data["metadata"]["resourceVersion"]
        try:
            resource.patch(namespace, name, **manifest)
            return
        except KubeHTTPException as e:
            if e.response.status_code != 409 or attempt == retries:
                raise


class Gateway(AuditedModel):
    app = models.ForeignKey('App', on_delete=models.CASCADE)
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    name = models.CharField(max_length=63, db_index=True)
    ports = models.JSONField(default=list)

    def log(self, message, level=logging.INFO):
        """Logs a message in the context of this service.

        This prefixes log messages with an application "tag" that the customized
        drycc-logspout will be on the lookout for.  When it's seen, the message-- usually
        an application event of some sort like releasing or scaling, will be considered
        as "belonging" to the application instead of the controller and will be handled
        accordingly.
        """
        logger.log(level, "[{}]: {}".format(self.app.id, message))

    def add(self, port, protocol):
        # check port
        if not self._check_port(port, protocol):
            return False, {"detail": "port is occupied"}
        self.ports.append({"port": port, "protocol": protocol})
        return True, None

    def remove(self, port, protocol):
        ports = []
        for item in self.ports:
            if item["port"] != port or item["protocol"] != protocol:
                ports.append(item)
        if len(ports) == len(self.ports):
            return False, {"detail": "no matching listener exists"}
        self.ports = ports
        return True, ""

    @property
    def addresses(self):
        data = self.scheduler().gateways.get(self.app.id, self.name, ignore_exception=True)
        if data.status_code != 200:
            return []
        addresses = data.json()["status"].get("addresses", [])
        return addresses

    @property
    def listeners(self):
        auto_tls = self.app.tls_set.latest().certs_auto_enabled
        listeners = []
        domains = list(self._get_tls_domain(auto_tls))
        for item in self.ports:
            port, protocol = item["port"], item["protocol"]
            if item["protocol"] in HOSTNAME_PROTOCOLS:
                for domain in domains:
                    listener = {
                        "allowedRoutes": {"namespaces": {"from": "All"}},
                        "name": self._get_listener_name(port, protocol, domains.index(domain) + 1),
                        "port": port,
                        "hostname": domain.domain,
                        "protocol": protocol,
                    }
                    secret_name = f"{self.app.id}-auto-tls" if auto_tls else (
                        domain.certificate.certname if domain.certificate else None)
                    if secret_name and protocol in TLS_PROTOCOLS:
                        listener["tls"] = {
                            "certificateRefs": [{"kind": "Secret", "name": secret_name}]}
                    listeners.append(listener)
            if protocol not in TLS_PROTOCOLS:
                listeners.append({
                    "allowedRoutes": {"namespaces": {"from": "All"}},
                    "name": self._get_listener_name(port, protocol, 0),
                    "port": port,
                    "protocol": protocol,
                })
        return listeners

    def refresh_to_k8s(self):
        kwargs = {"listeners": self.listeners, "gateway_class": settings.GATEWAY_CLASS}
        if self.app.tls_set.latest().certs_auto_enabled:
            kwargs["annotations"] = {"cert-manager.io/issuer": self.app.id}
        try:
            if len(kwargs["listeners"]) > 0:
                # 409 冲突(例如 Istio 并发回写 gateway status)时重试,
                # 避免误走 create 分支并携带残留 resourceVersion 触发 500
                put_resource(self.scheduler().gateways, self.app.id, self.name, kwargs)
            else:
                logger.debug("delete k8s resource when listeners are empty")
                self.scheduler().gateways.delete(
                    self.app.id, self.name, ignore_exception=True)
        except KubeException as e:
            raise ServiceUnavailable('Kubernetes gateway could not be created') from e

    def change_default_tls(self):
        if self.name != self.app.id:
            return False
        tls_enabled = (self.app.tls_set.latest().certs_auto_enabled and
                       self.app.domain_set.exists()) or self.app.domain_set.filter(
                           models.Q(certificate__isnull=False)).exists()
        if tls_enabled:
            return self.add(DEFAULT_HTTPS_PORT, "HTTPS")[0]
        return self.remove(DEFAULT_HTTPS_PORT, "HTTPS")[0]

    def save(self, *args, **kwargs):
        self.change_default_tls()
        super().save(*args, **kwargs)
        self.refresh_to_k8s()

    def delete(self, *args, **kwargs):
        try:
            self.scheduler().gateways.delete(self.app.id, self.name, ignore_exception=False)
        except KubeException:
            self.log(
                'Kubernetes gateway cannot be deleted: {}'.format(self.name),
                level=logging.ERROR,
            )
        return super().delete(*args, **kwargs)

    def _check_port(self, port, protocol):
        for item in self.ports:
            if item["port"] == port:
                if (item["protocol"] == protocol) or (
                        item["protocol"] != "UDP" and protocol != "UDP"):
                    return False
        return True

    def _get_tls_domain(self, auto_tls):
        domains = self.app.domain_set.all()
        if not auto_tls:
            domains = domains.exclude(certificate=None)
        return domains

    def _get_listener_name(self, port, protocol, index):
        if protocol in ("TCP", "TLS", "HTTP"):
            protocol = "TCP"
        elif protocol in ("HTTPS", ):
            protocol = "MIX"
        else:
            protocol = "UDP"
        return "-".join([protocol, str(port), str(index)]).lower()

    class Meta:
        get_latest_by = 'created'
        unique_together = (('app', 'name'), )
        ordering = ['-created']


class Route(AuditedModel):
    PROTOCOLS_CHOICES = {
        "TLSRoute": ("TCP", ),
        "TCPRoute": ("TCP", ),
        "UDPRoute": ("UDP", ),
        "GRPCRoute": ("HTTPS", ),
        "HTTPRoute": ("HTTP", "HTTPS"),
    }

    app = models.ForeignKey('App', on_delete=models.CASCADE)
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    kind = models.CharField(max_length=15, choices=[
        (key, '/'.join(value)) for key, value in PROTOCOLS_CHOICES.items()])
    name = models.CharField(max_length=63, db_index=True)
    port = models.PositiveIntegerField()
    rules = models.JSONField(default=list)
    routable = models.BooleanField(default=True)
    parent_refs = models.JSONField(default=list)
    ptype = models.CharField(max_length=PTYPE_MAX_LENGTH)

    @property
    def protocols(self):
        if self.kind not in self.PROTOCOLS_CHOICES:
            raise NotImplementedError("this kind is not supported")
        return self.PROTOCOLS_CHOICES[self.kind]

    @property
    def hostnames(self):
        return [domain.domain for domain in self.app.domain_set.filter(
                ptype=self.ptype)]

    @property
    def tls_force_hostnames(self):
        tls = self.app.tls_set.latest()
        q = Q(ptype=self.ptype)
        if not tls.certs_auto_enabled:
            q &= Q(certificate__isnull=False)
        domains = self.app.domain_set.filter(q)
        return [domain.domain for domain in domains]

    @property
    def http_forward_hostnames(self):
        # domains without a certificate, only reachable over plain HTTP
        force_hostnames = set(self.tls_force_hostnames)
        return [hostname for hostname in self.hostnames if hostname not in force_hostnames]

    @property
    def default_rules(self):
        service = get_object_or_404(self.app.service_set, ptype=self.ptype)
        backend_refs = []
        for item in service.ports:
            if item["port"] == self.port:
                backend_refs.append({
                    "kind": "Service",
                    "name": str(service),
                    "port": item["port"],
                    "weight": 100,
                })
        return [{"backendRefs": backend_refs}]

    def log(self, message, level=logging.INFO):
        """Logs a message in the context of this service.

        This prefixes log messages with an application "tag" that the customized
        drycc-logspout will be on the lookout for.  When it's seen, the message-- usually
        an application event of some sort like releasing or scaling, will be considered
        as "belonging" to the application instead of the controller and will be handled
        accordingly.
        """
        logger.log(level, "[{}]: {}".format(self.app.id, message))

    def check_rules(self):
        service = self.app.service_set.filter(
            ptype=self.ptype).first()
        ports = [item["port"] for item in service.ports]
        for rule in self.rules:
            for backend_ref in rule["backendRefs"]:
                port = backend_ref["port"]
                logger.info(f'check_rules port: {port}, ports:{ports}')
                backend_name = backend_ref["name"]
                svc= str(service)
                logger.info(f'check_rules backend_name: {backend_name}, svc:{svc}')
                # if port not in ports or backend_ref["name"] != str(service):
                if port not in ports:
                    return False, {"detail": "backendRefs associated with incorrect service"}
        return True, ""

    def refresh_to_k8s(self):
        if self.routable:
            parent_refs, http_parent_refs = self._get_all_parent_refs()
            tls = self.app.tls_set.latest()
            if self.kind == "HTTPRoute" and tls.https_enforced:
                # split HTTP(80) traffic by hostname: domains with
                # certificates get redirected to HTTPS while domains
                # without certificates keep being served over HTTP.
                # routes with empty hostnames/parent refs are removed
                # inside _refresh_http_route_to_k8s instead of being
                # created as catch-all redirects.
                self._https_enforced_to_k8s(http_parent_refs)
                # forward route 只服务无证书域名, 而无证书域名没有具名
                # 80 listener(不参与 gateway listener 生成), 需按 forward
                # 自身的 hostnames 过滤 refs(实际只保留通配 listener)。
                # 若沿用主 route 的 http refs, 会携带 redirect 域名的具名
                # listener ref, 全部成为 NoMatchingListenerHostname 噪音
                # 并造成无效 refs 膨胀。
                _, forward_http_refs = self._get_all_parent_refs(self.http_forward_hostnames)
                self._http_forward_to_k8s(forward_http_refs)
            elif self.kind == "HTTPRoute":
                parent_refs.extend(http_parent_refs)
                self.scheduler().httproute.delete(self.app.id, self._https_redirect_name)
                self.scheduler().httproute.delete(self.app.id, self._http_forward_name)
            else:
                parent_refs.extend(http_parent_refs)
            self._refresh_to_k8s(self.rules, parent_refs)
        else:
            self.scheduler().httproute.delete(self.app.id, self.name)
            self.scheduler().httproute.delete(self.app.id, self._https_redirect_name)
            self.scheduler().httproute.delete(self.app.id, self._http_forward_name)

    def change_default_tls(self):
        if self.app.id != self.name:
            return False
        tls_enabled = (self.app.tls_set.latest().certs_auto_enabled and
                       self.app.domain_set.exists()) or self.app.domain_set.filter(
                           models.Q(certificate__isnull=False)).exists()
        if tls_enabled:
            return self.attach(self.app.id, DEFAULT_HTTPS_PORT)[0]
        else:
            return self.detach(self.app.id, DEFAULT_HTTPS_PORT)[0]

    def attach(self, gateway_name, port):
        ok, msg = self._check_parent(gateway_name, port)
        if not ok:
            return ok, {"detail": msg}
        parent_ref = {"name": gateway_name, "port": port}
        if parent_ref in self.parent_refs:
            return False, {"detail": "gateway and port already exist in this route"}
        else:
            self.parent_refs.append(parent_ref)
        return True, ""

    def detach(self, gateway_name, port):
        parent_ref = {"name": gateway_name, "port": port}
        if parent_ref in self.parent_refs:
            self.parent_refs.remove(parent_ref)
        else:
            return False, {"detail": "gateway and port do not exist in this route"}
        return True, ""

    def save(self, *args, **kwargs):
        self.change_default_tls()
        ok, msg = self.check_rules()
        if not ok:
            raise ValueError(msg)
        super().save(*args, **kwargs)
        self.refresh_to_k8s()

    def delete(self, *args, **kwargs):
        try:
            k8s_route = getattr(self.scheduler(), self.kind.lower())
            k8s_route.delete(self.app.id, self.name, ignore_exception=False)
        except KubeException:
            self.log(
                'Kubernetes {} cannot be deleted: {}'.format(self.kind.lower(), self.name),
                level=logging.ERROR,
            )
        # remove the derived HTTPRoute resources so they do not linger in kubernetes
        self.scheduler().httproute.delete(self.app.id, self._https_redirect_name)
        self.scheduler().httproute.delete(self.app.id, self._http_forward_name)
        return super().delete(*args, **kwargs)

    @property
    def _https_redirect_name(self):
        return f"{self.name}-https-redirect"

    @property
    def _http_forward_name(self):
        return f"{self.name}-http-forward"

    def _check_parent(self, gateway_name, port):
        try:
            gateway = self.app.gateway_set.filter(name=gateway_name).latest()
        except Gateway.DoesNotExist:
            return False, f"this gateway {gateway_name} does not exist"
        is_listener_allowed = False
        for gateway_port in gateway.ports:
            if port == gateway_port.get("port") and \
                    self.kind.split("Route")[0] in gateway_port.get("protocol"):
                is_listener_allowed = True
        if not is_listener_allowed:
            return False, "listener does not exist, please add gateway listener first."
        for route in self.app.route_set.exclude(app=self.app, name=self.name):
            for parent_ref in route.parent_refs:
                if parent_ref["name"] == gateway_name and parent_ref["port"] == port:
                    if not set(route.protocols).issubset(HOSTNAME_PROTOCOLS) and (
                            set(route.protocols).issubset(self.protocols) or
                            set(self.protocols).issubset(route.protocols)):
                        return False, "this listener has already been referenced"
        return True, ""

    def _refresh_to_k8s(self, rules, parent_refs):
        manifest = {
            "rules": rules,
            "hostnames": self.hostnames,
            "parent_refs": parent_refs,
        }
        try:
            k8s_route = getattr(self.scheduler(), self.kind.lower())
            put_resource(k8s_route, self.app.id, self.name, manifest)
        except KubeException as e:
            raise ServiceUnavailable(
                f'Kubernetes {self.kind.lower()} could not be created') from e

    def _https_enforced_to_k8s(self, parent_refs):
        rules = [{
            "filters": [{
                "type": "RequestRedirect",
                "requestRedirect": {
                    "port": DEFAULT_HTTPS_PORT, "scheme": "https", "statusCode": 301
                }
            }]
        }]
        self._refresh_http_route_to_k8s(
            self._https_redirect_name, rules, self.tls_force_hostnames, parent_refs)

    def _http_forward_to_k8s(self, parent_refs):
        self._refresh_http_route_to_k8s(
            self._http_forward_name, self.rules, self.http_forward_hostnames, parent_refs)

    def _refresh_http_route_to_k8s(self, name, rules, hostnames, parent_refs):
        # a route without hostnames or parent refs would match every hostname
        # on the listener, so it has to be removed instead of created
        if len(hostnames) == 0 or len(parent_refs) == 0:
            self.scheduler().httproute.delete(self.app.id, name)
            return
        manifest = {
            "rules": rules,
            "hostnames": hostnames,
            "parent_refs": parent_refs,
        }
        try:
            put_resource(self.scheduler().httproute, self.app.id, name, manifest)
        except KubeException as e:
            raise ServiceUnavailable(
                f'Kubernetes httproute {name} could not be created') from e

    def _get_all_parent_refs(self, hostnames=None):
        """计算 route 最终下发到 K8s 的 parentRefs 列表。

        逻辑说明(修复 parentRefs 超出 K8s 32 条上限的问题):
        gateway 会为应用的每个域名生成一个带 hostname 的 listener(HTTP 端口
        额外生成一个不带 hostname 的通配 listener, HTTPS 端口没有通配)。
        旧逻辑只按端口/协议匹配, 会把该端口下全部域名的 listener 都塞进
        parentRefs, 其中与本 route 无关的域名既不产生任何路由(无用的 ref),
        又会随域名数量线性膨胀, 最终触发 K8s CRD 校验:
        "spec.parentRefs: Too many: 35: must have at most 32 items"。

        过滤规则(与 v1.13.1 行为对齐, 并保留 catch-all 兼容):
        1. hostname 为空的通配 listener -- 始终保留, 承接所有 Host 请求;
        2. route 自身 hostnames 为空(catch-all route) -- 保留该端口全部
           listener。因为 HTTPS listener 必带 hostname, 若按域名过滤会导致
           catch-all route 从 443 端口全部断流(旧行为等价保留);
        3. listener hostname 属于本 route 的域名 -- 保留, 这是真正生效的路由。
        其余(域名属于其他 route/ptype 的 listener)全部丢弃。

        hostnames 参数用于按指定域名集合过滤, 默认取 route 自身的域名
        (https_enforced 的 http-forward route 按无证书域名过滤)。
        """
        gateways = {}
        for gateway in self.app.gateway_set.filter(
                name__in=[item["name"] for item in self.parent_refs]):
            gateways[gateway.name] = gateway
        if hostnames is None:
            hostnames = self.hostnames
        parent_refs, http_parent_refs = [], []
        for item in self.parent_refs:
            gateway_name, port = item["name"], item["port"]
            if gateway_name not in gateways:
                continue
            gateway = gateways[gateway_name]
            for listener in gateway.listeners:
                hostname = listener.get('hostname', None)
                # 参照 docstring 中的三条过滤规则:
                # 通配 listener / catch-all route / hostname 命中本 route 域名
                if listener["port"] == port and listener["protocol"] in self.protocols and (
                        hostname is None or not hostnames or hostname in hostnames):
                    parent_ref = {
                        "group": "gateway.networking.k8s.io",
                        "kind": "Gateway",
                        "name": gateway_name,
                        "sectionName": listener["name"],
                    }
                    if listener["protocol"] == "HTTP" and listener["port"] == DEFAULT_HTTP_PORT:
                        http_parent_refs.append(parent_ref)
                    else:
                        parent_refs.append(parent_ref)
        return parent_refs, http_parent_refs

    class Meta:
        get_latest_by = 'created'
        unique_together = (('app', 'name'), )
        ordering = ['-created']
