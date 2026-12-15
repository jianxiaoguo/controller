import os
import json
import string
import random
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache

from api.models.app import App
from api.models.base import PTYPE_WEB
from api.models.build import Build
from api.models.gateway import Route, put_resource
from api.models.release import Release
from api.utils import validate_json
from api.tests import TEST_ROOT, DryccTransactionTestCase
from api.serializers.schemas.rules import SCHEMA as RULES_SCHEMA
from scheduler import KubeHTTPException

User = get_user_model()


class BaseGatewayTest(DryccTransactionTestCase):
    fixtures = ['tests.json']

    def setUp(self):
        self.user = User.objects.get(username='autotest')
        self.token = self.get_or_create_token(self.user)
        self.client.credentials(HTTP_AUTHORIZATION='Token ' + self.token)

    def tearDown(self):
        # make sure every test has a clean slate for k8s mocking
        cache.clear()

    def create_app_with_domain_and_deploy(self):
        app_id = self.create_app()
        response = self.client.post(
            '/v2/apps/{}/domains'.format(app_id),
            {'domain': 'test-domain.example.com', 'ptype': PTYPE_WEB}
        )
        self.assertEqual(response.status_code, 201, response.data)
        # check default gateway route
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(len(response.data["results"]), 0, response.data)
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"]), 0, response.data)
        # create a release so we can scale
        app = App.objects.get(id=app_id)
        user = User.objects.get(username='autotest')
        build = Build.objects.create(owner=user, app=app, image="qwerty")

        # create an initial release
        release = Release.objects.create(
            version=2,
            owner=user,
            app=app,
            config=app.config_set.latest(),
            build=build
        )
        # deploy
        release.deploy()
        return app_id

    def change_certs_auto(self, app_id, enabled):
        data = {'certs_auto_enabled': enabled}
        response = self.client.post(f'/v2/apps/{app_id}/tls', data)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data.get('certs_auto_enabled'), enabled, response.data)

    def create_gateway(self, app_id, name, port, protocol):
        response = self.client.post(
            '/v2/apps/{}/gateways/'.format(app_id),
            {'name': name, 'port': port, 'protocol': protocol}
        )
        self.assertEqual(response.status_code, 201)

    def create_tls_domain(self, app_id, ptype=PTYPE_WEB):
        cert_url = f'/v2/apps/{app_id}/certs'
        secret_name = ''.join(random.choice(string.ascii_lowercase) for _ in range(23))
        domain = 'autotest.example.com'

        with open('{}/certs/{}.key'.format(TEST_ROOT, domain)) as f:
            key = f.read()

        with open('{}/certs/{}.cert'.format(TEST_ROOT, domain)) as f:
            cert = f.read()
        response = self.client.post(
            cert_url,
            {
                'name': secret_name,
                'certificate': cert,
                'key': key
            }
        )
        self.assertEqual(response.status_code, 201)

        response = self.client.post(
            '/v2/apps/{}/domains'.format(app_id),
            {'domain': domain, 'ptype': ptype}
        )
        self.assertEqual(response.status_code, 201)
        response = self.client.post(
            '{}/{}/domain/'.format(cert_url, secret_name),
            {'domain': domain}
        )
        self.assertEqual(response.status_code, 201)
        return domain, secret_name


class PutResourceTest(BaseGatewayTest):
    """put_resource 下发 helper 的乐观锁冲突(409)与 404 行为测试。"""

    @staticmethod
    def _kube_exception(status_code):
        response = mock.MagicMock()
        response.status_code = status_code
        response.json.return_value = {}
        return KubeHTTPException(response, "test")

    def _resource(self, resource_version="1", get_error=None, patch_errors=None):
        resource = mock.MagicMock()
        if get_error is not None:
            resource.get.side_effect = get_error
        else:
            response = mock.MagicMock()
            response.json.return_value = {"metadata": {"resourceVersion": resource_version}}
            resource.get.return_value = response
        if patch_errors is not None:
            resource.patch.side_effect = patch_errors
        return resource

    def test_conflict_is_retried(self):
        # PATCH 遇 409 应重新 GET 后重试, 而不是误走 create 分支
        resource = self._resource(patch_errors=[self._kube_exception(409), None])
        put_resource(resource, "ns", "name", {"rules": []})
        self.assertEqual(resource.patch.call_count, 2)
        resource.create.assert_not_called()

    def test_create_on_404_strips_version(self):
        # 对象不存在时走 create, 且 create 不得携带 resourceVersion
        resource = self._resource(get_error=self._kube_exception(404))
        manifest = {"rules": [], "version": "stale"}
        put_resource(resource, "ns", "name", manifest)
        resource.create.assert_called_once()
        _, kwargs = resource.create.call_args
        self.assertNotIn("version", kwargs)

    def test_conflict_exhausted_raises(self):
        # 连续 409 重试耗尽后应原样抛出, 而不是吞掉或走 create
        resource = self._resource(patch_errors=self._kube_exception(409))
        with self.assertRaises(KubeHTTPException):
            put_resource(resource, "ns", "name", {"rules": []})
        self.assertEqual(resource.patch.call_count, 3)
        resource.create.assert_not_called()

    def test_get_error_is_propagated(self):
        # 非 404 的 GET 错误不应被当成"对象不存在"走 create
        resource = self._resource(get_error=self._kube_exception(503))
        with self.assertRaises(KubeHTTPException):
            put_resource(resource, "ns", "name", {"rules": []})
        resource.create.assert_not_called()


class GatewayTest(BaseGatewayTest):

    """Tests push notification from build system"""

    def test_create_gateway(self):
        app_id = self.create_app()
        self.create_gateway(app_id, 'bing-gateway', 8000, "HTTP")
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(response.data["count"], 1, response.data)

    def test_add_listener(self):
        app_id = self.create_app()
        gateway_name = 'bing-gateway'
        self.create_gateway(app_id, gateway_name, 8000, "HTTP")
        response = self.client.post(
            '/v2/apps/{}/gateways/'.format(app_id),
            {'name': gateway_name, 'port': 443, 'protocol': "HTTP"}
        )
        self.assertEqual(response.status_code, 201)
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        actual = None
        for result in response.data["results"]:
            if result["name"] == gateway_name:
                actual = json.loads(json.dumps(result))
                break
        expect = {
            "app": app_id,
            "owner": "autotest",
            "name": gateway_name,
            "listeners": [
                {
                    "name": "tcp-8000-%s" % 0,
                    "port": 8000,
                    "protocol": "HTTP",
                    "allowedRoutes": {"namespaces": {"from": "All"}}
                },
                {
                    "name": "tcp-443-%s" % 0,
                    "port": 443,
                    "protocol": "HTTP",
                    "allowedRoutes": {"namespaces": {"from": "All"}}
                }
            ],
            "addresses": [{
                "type": "IPAddress",
                "value": "172.22.108.207"
            }]
        }
        self.assertEqual(expect, actual)

    def add_listener(self, app_id, name, protocol, port):
        response = self.client.post(
            '/v2/apps/{}/gateways/'.format(app_id),
            {'name': name, 'port': port, 'protocol': protocol}
        )
        self.assertEqual(response.status_code, 201)
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        return app_id, response.data["results"]

    def add_tls_listener(self, name, protocol, port):
        app_id = self.create_app(name)
        domain, secret_name = self.create_tls_domain(app_id)
        app_id, results = self.add_listener(app_id, name, protocol, port)
        return app_id, domain, secret_name, results

    def test_add_tls_listener(self):
        port = 443
        name = "tls-gateway"
        _, domain, secret_name, results = self.add_tls_listener(name, "TLS", port)
        expect = [{
            'app': name, 'owner': 'autotest', 'name': name,
            'listeners': [{
                'allowedRoutes': {'namespaces': {'from': 'All'}},
                'name': 'tcp-443-1', 'port': 443, 'hostname': domain,
                'protocol': 'TLS',
                'tls': {'certificateRefs': [
                    {'kind': 'Secret', 'name': f"{secret_name}-certificate"}]}
            }],
            'addresses': [{'type': 'IPAddress', 'value': '172.22.108.207'}]
        }]
        self.assertEqual(results, expect)

    def test_add_https_listener(self):
        port = 443
        name = "bingo-gateway"
        _, domain, secret_name, results = self.add_tls_listener(name, "HTTPS", port)
        expect = [{
            'app': name,
            'owner': 'autotest',
            'name': name,
            'listeners': [{
                'allowedRoutes': {
                    'namespaces': {
                        'from': 'All'
                    }
                },
                'name': 'mix-%s-1' % port,
                'port': port,
                'hostname': domain,
                'protocol': 'HTTPS',
                'tls': {
                    'certificateRefs': [{
                        'kind': 'Secret',
                        'name': f"{secret_name}-certificate"
                    }]
                }
            }],
            'addresses': [{
                'type': 'IPAddress',
                'value': '172.22.108.207'
            }]
        }]
        self.assertEqual(results, expect)

    def test_add_http_listener(self):
        port = 80
        name = "bingo-gateway"
        _, domain, secret_name, results = self.add_tls_listener(name, "HTTP", port)
        expect = [{
            'app': 'bingo-gateway', 'owner': 'autotest', 'name': 'bingo-gateway',
            'listeners': [
                {
                    'allowedRoutes': {'namespaces': {'from': 'All'}},
                    'name': 'tcp-80-1',
                    'port': 80,
                    'hostname': domain,
                    'protocol': 'HTTP'
                },
                {
                    'allowedRoutes': {'namespaces': {'from': 'All'}},
                    'name': 'tcp-80-0',
                    'port': 80,
                    'protocol': 'HTTP'
                },
                {
                    'allowedRoutes': {'namespaces': {'from': 'All'}},
                    'name': 'mix-443-1',
                    'port': 443,
                    'hostname': domain,
                    'protocol': 'HTTPS',
                    'tls': {'certificateRefs': [
                        {'kind': 'Secret', 'name': f"{secret_name}-certificate"}]}
                }
            ],
            'addresses': [{'type': 'IPAddress', 'value': '172.22.108.207'}]
        }]
        self.assertEqual(results, expect)

    def test_add_udp_listener(self):
        port = 999
        name = "bingo-gateway"
        app_id = self.create_app(name)
        _, results = self.add_listener(app_id, name, "UDP", port)
        expect = [{
            'app': 'bingo-gateway',
            'owner': 'autotest',
            'name': 'bingo-gateway',
            'listeners': [{
                'allowedRoutes': {
                    'namespaces': {
                        'from': 'All'
                    }
                },
                'name': 'udp-999-0',
                'port': 999,
                'protocol': 'UDP'
            }],
            'addresses': [{
                'type': 'IPAddress',
                'value': '172.22.108.207'
            }]
        }]
        self.assertEqual(results, expect)

    def test_remove_domain(self):
        app_id, domain, _, _ = self.add_tls_listener("bingo-gateway", "HTTPS", 443)
        url = '/v2/apps/{app_id}/domains/{domain}'.format(domain=domain,
                                                          app_id=app_id)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 204)

        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(response.data["results"][0]["listeners"], [])

    def test_remove_tls(self):
        app_id, domain, secret_name, _ = self.add_tls_listener("bingo-gateway", "HTTPS", 443)
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(len(response.data["results"][0]["listeners"]), 1)
        response = self.client.delete(
            '{}/{}/domain/{}/'.format(f'/v2/apps/{app_id}/certs', secret_name, domain)
        )
        self.assertEqual(response.status_code, 204)
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(response.data["results"][0]["listeners"], [])
        return app_id

    def test_certs_auto_enabled(self):
        app_id = self.test_remove_tls()
        data = {'certs_auto_enabled': True}
        response = self.client.post(
            '/v2/apps/{}/tls'.format(app_id),
            data)
        self.assertEqual(response.status_code, 201, response.data)
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(len(response.data["results"][0]["listeners"]), 1)

    def test_remove_listener(self):
        app_id = self.create_app()
        self.create_gateway(app_id, 'bing-gateway', 8000, "HTTP")
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(response.data["count"], 1, response.data)
        # delete
        response = self.client.delete(
            '/v2/apps/{}/gateways/'.format(app_id),
            {'name': 'bing-gateway', 'port': 8000, 'protocol': "HTTP"}
        )
        self.assertEqual(response.status_code, 204)
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(response.data["count"], 0, response.data)

    def test_change_tls(self):
        app_id = self.create_app_with_domain_and_deploy()
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        expect = [{
            'allowedRoutes': {
                'namespaces': {
                    'from': 'All'
                }
            },
            'name': 'tcp-80-0',
            'port': 80,
            'protocol': 'HTTP'
        }]
        self.assertEqual(response.data["count"], 1, response.data)
        self.assertEqual(response.data["results"][0]["listeners"], expect, response.data)

        self.change_certs_auto(app_id, True)
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        self.assertEqual(response.data["count"], 1, response.data)
        expect = [{
            'app': app_id,
            'owner': 'autotest',
            'name': app_id,
            'listeners': [
                {
                    'allowedRoutes': {'namespaces': {'from': 'All'}},
                    'name': 'tcp-80-1',
                    'port': 80,
                    'hostname': 'test-domain.example.com',
                    'protocol': 'HTTP'
                },
                {
                    'allowedRoutes': {'namespaces': {'from': 'All'}},
                    'name': 'tcp-80-0',
                    'port': 80,
                    'protocol': 'HTTP'
                },
                {
                    'allowedRoutes': {'namespaces': {'from': 'All'}},
                    'name': 'mix-443-1',
                    'port': 443,
                    'hostname': 'test-domain.example.com',
                    'protocol': 'HTTPS',
                    'tls': {'certificateRefs': [{'kind': 'Secret', 'name': f'{app_id}-auto-tls'}]}
                }
            ],
            'addresses': [{'type': 'IPAddress', 'value': '172.22.108.207'}]
        }]
        self.assertEqual(response.data["results"], expect, response.data)

        self.change_certs_auto(app_id, False)
        response = self.client.get('/v2/apps/{}/gateways/'.format(app_id))
        expect = [{
            'allowedRoutes': {
                'namespaces': {
                    'from': 'All'
                }
            },
            'name': 'tcp-80-0',
            'port': 80,
            'protocol': 'HTTP'
        }]
        self.assertEqual(response.data["count"], 1, response.data)
        self.assertEqual(response.json()["results"][0]["listeners"], expect, response.data)


class RouteTest(BaseGatewayTest):

    def create_route(self, app_id, route_name="test-route",
                     ptype="task", kind="HTTPRoute"):
        # create service
        port = 5000
        response = self.client.post(
            '/v2/apps/{}/services'.format(app_id),
            {
                'port': port,
                'protocol': 'TCP',
                'target_port': port,
                'ptype': ptype
            }
        )
        self.assertEqual(response.status_code, 201, response.data)
        # create route
        response = self.client.post(
            '/v2/apps/{}/routes/'.format(app_id),
            {
                "port": 5000,
                "ptype": ptype,
                "kind": kind,
                "name": route_name,
            }
        )
        self.assertEqual(response.status_code, 201, response.data)
        return ptype, port, route_name

    def test_create_route(self):
        app_id = self.create_app()
        self.create_route(app_id)
        # create route error
        response = self.client.post(
            '/v2/apps/{}/routes/'.format(app_id),
            {
                "port": 5000,
                "ptype": "no-exists",
                "kind": "HTTPRoute",
                "name": "test-route-1",
            }
        )
        self.assertEqual(response.status_code, 404)

    def test_hostnames(self):
        app_id = self.create_app()
        ptype, port, route_name = self.create_route(app_id)
        response = self.client.post(
            '/v2/apps/{}/domains'.format(app_id),
            {'domain': "domain1.test.com", 'ptype': ptype}
        )
        self.assertEqual(response.status_code, 201)
        route = Route.objects.get(app__id=app_id)
        self.assertEqual(route.hostnames, ["domain1.test.com"])

        response = self.client.post(
            '/v2/apps/{}/domains'.format(app_id),
            {'domain': "domain2.test.com", 'ptype': "web-1"}
        )
        self.assertEqual(response.status_code, 201)
        route = Route.objects.get(app__id=app_id)
        self.assertEqual(route.hostnames, ["domain1.test.com"])

        response = self.client.post(
            '/v2/apps/{}/domains'.format(app_id),
            {'domain': "domain3.test.com", 'ptype': ptype}
        )
        self.assertEqual(response.status_code, 201)
        route = Route.objects.get(app__id=app_id)
        self.assertEqual(route.hostnames, ["domain1.test.com", "domain3.test.com"])

    def test_route_attach(self):
        app_id = self.create_app()
        ptype, port, route_name = self.create_route(app_id)
        gateway_name_1 = 'bing-gateway-1'
        self.create_gateway(app_id, gateway_name_1, 5000, "HTTP")
        self.client.patch(
            '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_1,
                "port": port
            }
        )
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"][0]["parent_refs"]), 1)
        gateway_name_2 = 'bing-gateway-2'
        self.create_gateway(app_id, gateway_name_2, 5000, "HTTP")
        self.client.patch(
            '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_2,
                "port": port
            }
        )
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"][0]["parent_refs"]), 2)
        return ptype, app_id, gateway_name_1, gateway_name_2, port, route_name

    def test_route_check_parent_ok(self):
        app_id = self.create_app()
        _, port, route_name = self.create_route(app_id, "myroute1", "test")
        gateway_name_1 = 'bing-gateway-1'
        self.create_gateway(app_id, gateway_name_1, 5000, "HTTP")
        self.client.patch(
            '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_1,
                "port": port
            }
        )
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"][0]["parent_refs"]), 1)
        # create other route
        _, port, route_name = self.create_route(app_id, "myroute2", "mytest")
        response = self.client.patch(
            '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_1,
                "port": port
            }
        )
        self.assertEqual(response.status_code, 204)

    def test_route_check_parent_err(self):
        app_id = self.create_app()
        _, port, route_name = self.create_route(app_id, "myroute1", "test", "TCPRoute")
        gateway_name_1 = 'bing-gateway-1'
        self.create_gateway(app_id, gateway_name_1, 5000, "TCP")
        self.client.patch(
            '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_1,
                "port": port
            }
        )
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"][0]["parent_refs"]), 1)
        # create other route
        _, port, route_name = self.create_route(app_id, "myroute2", "mytest", "TCPRoute")
        response = self.client.patch(
            '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_1,
                "port": port
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['detail'], 'this listener has already been referenced')

    def test_route_detach(self):
        _, app_id, gateway_name_1, gateway_name_2, port, route_name = self.test_route_attach()
        self.client.patch(
            '/v2/apps/{}/routes/{}/detach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_1,
                "port": port
            }
        )
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"][0]["parent_refs"]), 1)

        self.client.patch(
            '/v2/apps/{}/routes/{}/detach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_2,
                "port": port
            }
        )
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"][0]["parent_refs"]), 0)

        response = self.client.patch(
            '/v2/apps/{}/routes/{}/detach/'.format(app_id, route_name),
            {
                "gateway": gateway_name_2,
                "port": port
            }
        )
        self.assertEqual(response.status_code, 400)

    def test_route_parent_refs_limit(self):
        # K8s Gateway API limits spec.parentRefs to 32 items.
        # parentRefs should only reference listeners whose hostname belongs
        # to the route itself (or wildcard listeners without hostname),
        # not every listener of the bound gateway.
        app_id = self.create_app()
        self.change_certs_auto(app_id, True)
        ptype, port, route_name = self.create_route(app_id)
        # the only domain matching the route ptype
        response = self.client.post(
            '/v2/apps/{}/domains'.format(app_id),
            {'domain': 'route-domain.example.com', 'ptype': ptype}
        )
        self.assertEqual(response.status_code, 201, response.data)
        # 34 domains belonging to other ptypes
        for index in range(34):
            response = self.client.post(
                '/v2/apps/{}/domains'.format(app_id),
                {'domain': 'other{}.example.com'.format(index), 'ptype': 'other-{}'.format(index)}
            )
            self.assertEqual(response.status_code, 201, response.data)
        gateway_name = 'bing-gateway'
        self.create_gateway(app_id, gateway_name, port, "HTTP")
        response = self.client.patch(
            '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
            {"gateway": gateway_name, "port": port}
        )
        self.assertEqual(response.status_code, 204)

        app = App.objects.get(id=app_id)
        data = app.scheduler().httproute.get(app_id, route_name).json()
        parent_refs = data["spec"]["parentRefs"]
        # only the wildcard listener and the listener bound to the route
        # hostname should end up in parentRefs
        self.assertEqual(len(parent_refs), 2, parent_refs)
        gateway_data = app.scheduler().gateways.get(app_id, gateway_name).json()
        route_listeners = [
            item for item in gateway_data["spec"]["listeners"]
            if item["port"] == port and item.get("hostname") == 'route-domain.example.com'
        ]
        self.assertEqual(len(route_listeners), 1, gateway_data["spec"]["listeners"])
        section_names = {item["sectionName"] for item in parent_refs}
        self.assertEqual(section_names, {'tcp-5000-0', route_listeners[0]["name"]})

    def test_route_parent_refs_catch_all(self):
        # a route with no hostname (catch-all) must keep referencing every
        # listener of the bound gateway, including HTTPS listeners which
        # always carry a hostname (there is no wildcard HTTPS listener)
        app_id = self.create_app()
        self.change_certs_auto(app_id, True)
        # domains belong to other ptypes, the route itself stays catch-all
        for index in range(3):
            response = self.client.post(
                '/v2/apps/{}/domains'.format(app_id),
                {'domain': 'domain{}.example.com'.format(index), 'ptype': 'other-{}'.format(index)}
            )
            self.assertEqual(response.status_code, 201, response.data)
        gateway_name = 'bing-gateway'
        self.create_gateway(app_id, gateway_name, 443, "HTTPS")
        ptype, port, route_name = self.create_route(app_id, route_name="catch-all")
        self.client.patch(
            '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
            {"gateway": gateway_name, "port": 443}
        )
        # change_default_tls attaches the app gateway 443 listener as well,
        # detach it to keep the assertion focused on the single gateway
        app = App.objects.get(id=app_id)
        route = Route.objects.get(app__id=app_id, name=route_name)
        route.detach(app_id, 443)
        route.parent_refs = [{"name": gateway_name, "port": 443}]
        route.save()
        route.refresh_to_k8s()

        data = app.scheduler().httproute.get(app_id, route_name).json()
        parent_refs = data["spec"]["parentRefs"]
        gateway_data = app.scheduler().gateways.get(app_id, gateway_name).json()
        https_listeners = [
            item for item in gateway_data["spec"]["listeners"] if item["port"] == 443]
        self.assertEqual(len(parent_refs), len(https_listeners), parent_refs)
        section_names = {item["sectionName"] for item in parent_refs}
        self.assertEqual(section_names, {item["name"] for item in https_listeners})

    def test_app_settings_change_routable(self):
        _, app_id, _, _, _, route_name = self.test_route_attach()
        # Set routable to false
        response = self.client.post(
            f'/v2/apps/{app_id}/settings',
            {'routable': False}
        )
        self.assertEqual(response.status_code, 201, response.data)
        app = App.objects.get(id=app_id)
        response = app.scheduler().httproute.get(app_id, route_name, ignore_exception=True)
        self.assertEqual(response.status_code, 404)
        # Set routable to false
        response = self.client.post(
            f'/v2/apps/{app_id}/settings',
            {'routable': True}
        )
        response = app.scheduler().httproute.get(app_id, route_name, ignore_exception=True)
        self.assertEqual(response.status_code, 200)

    def test_route_delete(self):
        app_id = self.create_app()
        _, _, route_name = self.create_route(app_id)
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"]), 1)
        response = self.client.delete(
            '/v2/apps/{}/routes/{}/'.format(app_id, route_name),
        )
        self.assertEqual(response.status_code, 204)
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"]), 0)

    def test_rule_get(self):
        app_id = self.create_app()
        ptype, _, route_name = self.create_route(app_id)
        response = self.client.get(
            '/v2/apps/{}/routes/{}/rules/'.format(app_id, route_name),
        )
        expect = [{
            'backendRefs': [{
                'kind': 'Service',
                'name': '%s-%s' % (app_id, ptype),
                'port': 5000,
                'weight': 100
            }]
        }]
        self.assertEqual(response.data, expect)

    def test_schemas(self):
        for rule in os.listdir("{}/rules/".format(TEST_ROOT)):
            with open("{}/rules/{}".format(TEST_ROOT, rule)) as f:
                data = f.read()
                try:
                    validate_json(json.loads(data), RULES_SCHEMA)
                except Exception as e:
                    raise self.failureException("validate %s rule error: %s" % (rule, str(e)))

    def test_rule_set(self):
        app_id = self.create_app()
        ptype, _, route_name = self.create_route(app_id)
        expect = [{
            "backendRefs": [{
                "kind": "Service",
                "name": "%s-%s" % (app_id, ptype),
                "port": 5000,
                "weight": 100
            }]
        }]
        response = self.client.put(
            '/v2/apps/{}/routes/{}/rules/'.format(app_id, route_name),
            json.dumps(expect),
            content_type="application/json",
        )
        response = self.client.get(
            '/v2/apps/{}/routes/{}/rules/'.format(app_id, route_name),
        )
        self.assertEqual(json.dumps(response.data), json.dumps(expect))
        expect = [{
            "backendRefs": [{
                "kind": "Service",
                "name": "%s-%s-noexits" % (app_id, ptype),
                "port": 5000,
                "weight": 100
            }]
        }]
        response = self.client.put(
            '/v2/apps/{}/routes/{}/rules/'.format(app_id, route_name),
            json.dumps(expect),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_route_https_enforced_split(self):
        # https_enforced 开启后 80 端口按域名分流: 带证书域名 301 到
        # https(redirect route), 无证书域名继续走 HTTP(forward route)。
        # forward 的 parentRefs 需按自身 hostnames 过滤, 无证书域名没有
        # 具名 80 listener, 只应引用通配 listener(tcp-80-0)。
        app_id = self.create_app()
        ptype, _, route_name = self.create_route(app_id, route_name="split-route")
        cert_domain, _ = self.create_tls_domain(app_id, ptype=ptype)
        plain_domain = 'plain.example.com'
        response = self.client.post(
            '/v2/apps/{}/domains'.format(app_id),
            {'domain': plain_domain, 'ptype': ptype}
        )
        self.assertEqual(response.status_code, 201, response.data)
        gateway_name = 'split-gateway'
        self.create_gateway(app_id, gateway_name, 80, "HTTP")
        self.create_gateway(app_id, gateway_name, 443, "HTTPS")
        for port in (80, 443):
            response = self.client.patch(
                '/v2/apps/{}/routes/{}/attach/'.format(app_id, route_name),
                {"gateway": gateway_name, "port": port}
            )
            self.assertEqual(response.status_code, 204, response.data)

        app = App.objects.get(id=app_id)
        # 开启 https_enforced, 触发全部 route 重新下发
        response = self.client.post(f'/v2/apps/{app_id}/tls', {'https_enforced': True})
        self.assertEqual(response.status_code, 201, response.data)

        # 主 route: 只保留 443 的带证书域名 listener
        data = app.scheduler().httproute.get(app_id, route_name).json()
        self.assertEqual(
            [item["sectionName"] for item in data["spec"]["parentRefs"]],
            ["mix-443-1"], data["spec"]["parentRefs"])

        # redirect route: hostnames 只含带证书域名, refs = 具名 + 通配
        redirect_name = f'{route_name}-https-redirect'
        data = app.scheduler().httproute.get(app_id, redirect_name).json()
        self.assertEqual(data["spec"]["hostnames"], [cert_domain], data["spec"])
        self.assertEqual(
            {item["sectionName"] for item in data["spec"]["parentRefs"]},
            {"tcp-80-1", "tcp-80-0"}, data["spec"]["parentRefs"])

        # forward route: hostnames 只含无证书域名, refs 只挂 80 通配 listener
        forward_name = f'{route_name}-http-forward'
        data = app.scheduler().httproute.get(app_id, forward_name).json()
        self.assertEqual(data["spec"]["hostnames"], [plain_domain], data["spec"])
        self.assertEqual(
            [item["sectionName"] for item in data["spec"]["parentRefs"]],
            ["tcp-80-0"], data["spec"]["parentRefs"])

        # 关闭 https_enforced: redirect/forward 删除, 主 route 恢复挂 80
        response = self.client.post(f'/v2/apps/{app_id}/tls', {'https_enforced': False})
        self.assertEqual(response.status_code, 201, response.data)
        for name in (redirect_name, forward_name):
            response = app.scheduler().httproute.get(app_id, name, ignore_exception=True)
            self.assertEqual(response.status_code, 404, name)
        data = app.scheduler().httproute.get(app_id, route_name).json()
        self.assertEqual(
            {item["sectionName"] for item in data["spec"]["parentRefs"]},
            {"tcp-80-1", "tcp-80-0", "mix-443-1"}, data["spec"]["parentRefs"])

    def test_change_tls(self):
        app_id = self.create_app_with_domain_and_deploy()
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"]), 1, response.data)
        expect = [{
            'name': f'{app_id}',
            'port': 80
        }]
        # enable tls
        self.change_certs_auto(app_id, True)
        self.assertEqual(response.data["results"][0]["parent_refs"], expect, response.data)
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"]), 1, response.data)
        expect = [{
            'name': f'{app_id}',
            'port': 80
        }, {
            'name': f'{app_id}',
            'port': 443
        }]
        self.assertEqual(len(response.data["results"]), 1, response.data)
        self.assertEqual(response.data["results"][0]["parent_refs"], expect, response.data)
        # disable tls
        self.change_certs_auto(app_id, False)
        response = self.client.get('/v2/apps/{}/routes/'.format(app_id))
        self.assertEqual(len(response.data["results"]), 1, response.data)
        expect = [{
            'name': f'{app_id}',
            'port': 80
        }]
        self.assertEqual(len(response.data["results"]), 1, response.data)
        self.assertEqual(response.data["results"][0]["parent_refs"], expect, response.data)
