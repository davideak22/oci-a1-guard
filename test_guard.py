"""Offline tests. No real credentials, metadata calls or OCI transport."""
import contextlib
import datetime as dt
import email.utils
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch

import oci
from oci.exceptions import ServiceError
import guard as g

ADS = ['ad1', 'ad2', 'ad3']
VM = 'ocid1.instance.oc1.eu-frankfurt-1.example'
CFG = dict(root='ocid1.tenancy.oc1..example', target='target', name='test', image='img',
           subnet='subnet', ssh='test', profile='')
START = 1800000000


def reply(data):
    return Obj(data=data, headers={})


def error(status=500, code='InternalError', msg='Out of host capacity.', retry=None):
    return ServiceError(status, code, {} if retry is None else {'Retry-After': retry}, msg)


class Job(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.use(patch.object(g, 'BASE', Path(tmp.name)))
        self.clock = self.use(patch.object(g.time, 'time', return_value=START))
        self.s = dict(config=CFG.copy(), start=START, deadline=START + g.WEEK, next=0,
                      attempts=0, throttles=0, ads=ADS, vcn='vcn')
        g.save(self.s, 'ready', 'approved')
        self.cloud = c = object.__new__(g.Cloud)
        c.root, c.c = CFG['root'], CFG.copy()
        for attr in ('identity', 'compute', 'osp', 'storage', 'network', 'usage', 'work', 'limits'):
            setattr(c, attr, Mock())
        self.plan = Obj(plan_type='FREE_TIER', time_start=dt.datetime(2020, 1, 1, tzinfo=g.UTC),
                        upgrade_state='PROMO', is_intent_to_pay=False, time_plan_upgrade=None)
        c.osp.list_subscriptions.return_value = reply(Obj(items=[self.plan]))
        self.region = Obj(region_name=g.REGION, is_home_region=True, status='READY')
        c.identity.list_region_subscriptions.return_value = reply([self.region])
        c.identity.list_availability_domains.return_value = reply([Obj(name=x) for x in reversed(ADS)])
        c.identity.list_compartments.return_value = reply([Obj(id='target', lifecycle_state='ACTIVE')])
        self.img = Obj(id='img', listing_type=None, compartment_id=None, size_in_mbs=47694,
                       display_name='Canonical-Ubuntu-24.04-Minimal-aarch64-2026.06.29-0',
                       lifecycle_state='AVAILABLE')
        c.compute.get_image.return_value = reply(self.img)
        c.compute.get_image_shape_compatibility_entry.return_value = reply(Obj(image_id='img', shape=g.SHAPE))
        self.subnet = Obj(id='subnet', lifecycle_state='AVAILABLE', availability_domain=None,
                          prohibit_public_ip_on_vnic=False, prohibit_internet_ingress=False,
                          vcn_id='vcn', route_table_id='rt', cidr_block='10.1.0.0/24')
        c.network.get_subnet.return_value = reply(self.subnet)
        c.network.get_vcn.return_value = reply(Obj(id='vcn', lifecycle_state='AVAILABLE'))
        route = Obj(destination_type='CIDR_BLOCK', destination='0.0.0.0/0',
                    network_entity_id='ocid1.internetgateway.example')
        c.network.get_route_table.return_value = reply(Obj(vcn_id='vcn', lifecycle_state='AVAILABLE',
                                                          route_rules=[route]))
        c.network.get_internet_gateway.return_value = reply(Obj(is_enabled=True, vcn_id='vcn',
                                                               lifecycle_state='AVAILABLE'))
        self.row = Obj(sku_name='Block Volume', sku_part_number='test', is_forecast=False)
        c.usage.request_summarized_usages.return_value = reply(Obj(items=[self.row]))
        c.compute.list_instances.return_value = reply([])
        self.disk = Obj(size_in_gbs=47, lifecycle_state='AVAILABLE')
        c.storage.list_boot_volumes.side_effect = lambda compartment_id: reply(
            [self.disk] if compartment_id == c.root else [])
        c.storage.list_volumes.return_value = reply([])
        self.pending = c.work.list_work_requests
        self.pending.return_value = reply([])
        self.used, self.extra, self.quota = 47, 0, 200
        c.limits.list_limit_values.side_effect = lambda root, service, name: reply([
            Obj(name=name, scope_type='AD', availability_domain=a, value=200) for a in ADS])
        def availability(service, name, cid, availability_domain):
            used = self.used if service == 'block-storage' else self.extra
            return reply(Obj(used=used if availability_domain == ADS[0] else 0,
                             fractional_usage=None, fractional_availability=None,
                             available=self.quota if cid == 'target' else 200))
        c.limits.get_resource_availability.side_effect = availability
        self.launch = c.compute.launch_instance
        self.launch.return_value = reply(Obj(id=VM))
        self.vm = Obj(id=VM, display_name='test', freeform_tags={'a1-guard': 'test'},
                      lifecycle_state='RUNNING', image_id='img', shape=g.SHAPE,
                      shape_config=Obj(ocpus=2, memory_in_gbs=12),
                      launch_options=Obj(is_encryption_in_transit_enabled=True),
                      instance_options=Obj(are_legacy_imds_endpoints_disabled=True))
        c.compute.get_instance.return_value = reply(self.vm)
        c.compute.list_vnic_attachments.return_value = reply([Obj(lifecycle_state='ATTACHED', vnic_id='v')])
        c.network.get_vnic.return_value = reply(Obj(is_primary=True, subnet_id='subnet', public_ip='192.0.2.1'))
        self.factory = self.use(patch.object(g, 'Cloud', return_value=c))

    def use(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def tick(self, advance=0):
        self.clock.return_value += advance
        with g.locked():
            g.tick(g.read())
        self.s = g.read()
        return self.s['phase']

    def blocked(self):
        self.assertEqual(self.tick(), 'review')
        self.tick(5000)
        self.launch.assert_not_called()

    def test_capacity_rotation_and_tokens(self):
        self.launch.side_effect = error()
        for _ in range(4):
            self.assertEqual(self.tick(), 'ready')
            self.assertTrue(900 <= self.s['next'] - self.clock.return_value <= 1020)
            self.tick(899)
            self.clock.return_value = self.s['next']
        calls = self.launch.call_args_list
        self.assertEqual([x.args[0].availability_domain for x in calls], ADS + ADS[:1])
        self.assertEqual(len({x.kwargs['opc_retry_token'] for x in calls}), 4)

    def test_payload_and_success(self):
        self.assertEqual(self.tick(), 'verify')
        q = self.launch.call_args.args[0]
        self.assertEqual((q.shape, q.shape_config.ocpus, q.shape_config.memory_in_gbs), (g.SHAPE, 2, 12))
        self.assertIsNone(q.fault_domain)
        self.assertEqual(q.source_details.source_type, 'image')
        self.assertIsNone(q.source_details.boot_volume_size_in_gbs)
        self.assertIsNone(q.source_details.boot_volume_vpus_per_gb)
        self.assertTrue(q.create_vnic_details.assign_public_ip)
        self.assertTrue(q.instance_options.are_legacy_imds_endpoints_disabled)
        self.assertTrue(q.is_pv_encryption_in_transit_enabled)
        self.assertEqual(q.metadata['ssh_authorized_keys'], CFG['ssh'])
        self.vm.lifecycle_state = 'PROVISIONING'
        self.assertEqual(self.tick(120), 'verify')
        self.vm.lifecycle_state = 'RUNNING'
        self.assertEqual(self.tick(120), 'done')
        self.assertEqual(self.s['ip'], '192.0.2.1')
        self.assertFalse((g.BASE / 'active').exists())
        self.assertEqual(self.tick(g.WEEK), 'done')
        self.launch.assert_called_once()
        with self.assertRaises(g.Halt):
            g.approval(self.s)

    def test_throttle_backoff_and_hard_stop(self):
        self.launch.side_effect = error(429, 'TooManyRequests', 'slow', '2050')
        for n in range(1, 4):
            self.assertEqual(self.tick(), 'review' if n == 3 else 'ready')
            self.assertGreaterEqual(self.s['next'] - self.clock.return_value, max(2050, 900 * 2**n))
            self.clock.return_value = self.s['next']
        self.tick()
        self.assertEqual(self.launch.call_count, 3)

    def test_preflight_throttle_date(self):
        date = email.utils.formatdate(START + 5000, usegmt=True)
        self.cloud.osp.list_subscriptions.side_effect = error(429, 'TooManyRequests', 'slow', date)
        self.assertEqual(self.tick(), 'ready')
        self.assertGreaterEqual(self.s['next'], START+5000)
        self.tick(4900)
        self.launch.assert_not_called()
        self.cloud.osp.list_subscriptions.assert_called_once()

    def test_malformed_retry_after(self):
        self.launch.side_effect = error(429, 'TooManyRequests', 'slow', 'wrong')
        self.assertEqual(self.tick(), 'review')
        self.assertTrue(self.s['blocked'])

    def test_auth_failure(self):
        self.factory.side_effect = error(401, 'NotAuthenticated', 'DO-NOT-LOG')
        self.blocked()
        self.assertNotIn('DO-NOT-LOG', str(self.s))

    def test_iam_failure(self):
        self.cloud.storage.list_volumes.side_effect = error(403, 'NotAuthorized')
        self.blocked()

    def test_quota(self):
        self.quota = 1
        self.blocked()

    def test_paid(self):
        self.plan.plan_type = 'PAYG'
        self.blocked()

    def test_trial(self):
        self.plan.time_start = dt.datetime.now(g.UTC)
        self.blocked()

    def test_upgrade(self):
        self.plan.upgrade_state = 'SUBMITTED'
        self.blocked()

    def test_wrong_region(self):
        self.region.is_home_region = False
        self.blocked()

    def test_storage(self):
        self.disk.size_in_gbs = self.used = 151
        self.blocked()

    def test_missing_counter(self):
        self.used = None
        self.blocked()

    def test_missing_scope(self):
        self.cloud.limits.list_limit_values.side_effect = lambda *a, **k: reply([])
        self.blocked()

    def test_stale_counter(self):
        self.used = 44
        self.blocked()

    def test_stopped_instance(self):
        self.vm.lifecycle_state = 'STOPPED'
        self.vm.display_name, self.vm.freeform_tags = 'other', {}
        self.cloud.compute.list_instances.return_value = reply([self.vm])
        self.blocked()

    def test_container_usage(self):
        self.extra = 1
        self.blocked()

    def test_other_monthly_use(self):
        self.row.sku_name = 'Compute - Ampere A1 Memory'
        self.blocked()

    def test_empty_usage(self):
        self.cloud.usage.request_summarized_usages.return_value = reply(Obj(items=[]))
        self.blocked()

    def test_image(self):
        self.img.compartment_id = 'custom'
        self.blocked()

    def test_public_subnet(self):
        self.subnet.prohibit_public_ip_on_vnic = True
        self.blocked()

    def test_pending(self):
        self.pending.return_value = reply([Obj(status='ACCEPTED')])
        self.blocked()

    def test_duplicate_page_two(self):
        self.cloud.compute.list_instances.side_effect = [
            Obj(data=[], headers={'opc-next-page':'2'}), reply([self.vm])]
        self.blocked()
        self.assertEqual(self.cloud.compute.list_instances.call_args.kwargs['page'], '2')

    def test_timeout_unresolved(self):
        self.launch.side_effect = TimeoutError()
        self.pending.side_effect = [reply([]), reply([Obj(status='IN_PROGRESS')])]
        self.assertEqual(self.tick(), 'review')
        self.assertIn('Pending', self.s['reason'])
        with self.assertRaises(g.Halt):
            g.approval(self.s)
        self.tick(86401)
        self.launch.assert_called_once()

    def test_timeout_found(self):
        self.launch.side_effect = TimeoutError()
        self.cloud.compute.list_instances.side_effect = [reply([]), reply([]), reply([self.vm])]
        self.assertEqual(self.tick(), 'done')
        self.launch.assert_called_once()

    def test_interruption_during_post(self):
        self.launch.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertEqual(g.read()['phase'], 'posting')
        self.cloud.compute.list_instances.return_value = reply([self.vm])
        self.assertEqual(self.tick(2000), 'done')
        self.launch.assert_called_once()

    def test_interruption_preflight(self):
        self.factory.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.blocked()

    def test_ambiguous_success(self):
        self.launch.return_value = reply(None)
        self.assertEqual(self.tick(), 'review')
        self.assertIn('token', self.s)
        self.tick(2000)
        self.launch.assert_called_once()

    def test_unknown_error(self):
        self.launch.side_effect = error(500, 'InternalError', 'Billing issue. Out of host capacity.')
        self.assertEqual(self.tick(), 'review')
        self.tick(2000)
        self.launch.assert_called_once()

    def test_quota_at_launch(self):
        self.launch.side_effect = error(400, 'LimitExceeded', 'Limit reached.')
        self.assertEqual(self.tick(), 'review')
        self.tick(2000)
        self.launch.assert_called_once()

    def test_account_restriction(self):
        self.launch.side_effect = error(403, 'NotAuthorized', 'Account suspended.')
        self.assertEqual(self.tick(), 'review')
        self.assertEqual(self.pending.call_count, 1)
        self.tick(2000)
        self.launch.assert_called_once()

    def test_expiry(self):
        self.assertEqual(self.tick(g.WEEK), 'paused')
        self.factory.assert_not_called()

    def test_expiry_mid_preflight(self):
        self.cloud.request = Mock(side_effect=lambda ad: self.clock.__setattr__('return_value', START+g.WEEK))
        self.blocked()

    def test_clock_rollback(self):
        self.assertEqual(self.tick(-900), 'paused')
        self.launch.assert_not_called()

    def test_stop(self):
        g.write(g.BASE/'stop', '')
        self.assertEqual(self.tick(), 'paused')
        self.launch.assert_not_called()

    def test_lock(self):
        with g.locked(), self.assertRaises(g.Halt), g.locked():
            self.fail()
        self.assertEqual((g.BASE/'state.json').stat().st_mode & 0o777, 0o600)

    def test_approval_and_dry_run(self):
        g.save(self.s, 'paused', 'setup')
        with patch.object(g, 'fingerprint', return_value='fp'), patch.object(g, 'systemctl') as ctl, \
                patch('builtins.input', return_value=''), contextlib.redirect_stdout(io.StringIO()):
            g.approval(self.s, dry=True)
            g.approval(self.s)
            ctl.assert_not_called()
            self.assertEqual(g.read()['phase'], 'paused')
            with patch('builtins.input', return_value='APPROVE'), \
                    patch('subprocess.check_output', return_value='yes'):
                g.approval(self.s)
            ctl.assert_called_once_with('enable', '--now', g.TIMER)
            self.assertEqual(g.read()['phase'], 'ready')
        self.launch.assert_not_called()


class Transport(unittest.TestCase):
    def setUp(self):
        def fake_imds(signer, **kw):
            signer.region, signer.tenancy_id = g.REGION, CFG['root']
        with patch.dict(os.environ, {'HTTPS_PROXY': 'invalid'}), patch.object(
                oci.auth.signers.InstancePrincipalsSecurityTokenSigner, '__init__', fake_imds):
            self.cloud = g.Cloud(CFG)
            self.assertEqual(os.environ['OCI_HEADER_PARSING_ERROR_MAX_RETRIES'], '0')
            self.assertNotIn('HTTPS_PROXY', os.environ)
        self.client = self.cloud.compute

    def test_wire_payload(self):
        with patch.object(self.client.base_client, 'request') as request:
            self.client.launch_instance(self.cloud.request('ad'), opc_retry_token='mock')
        request.assert_called_once()
        wire = request.call_args.args[0]
        self.assertIn('eu-frankfurt-1.', wire.url)
        self.assertNotIn('{', wire.url)
        self.assertEqual(wire.header_params['opc-retry-token'], 'mock')
        body = json.loads(wire.body)
        self.assertEqual(body['sourceDetails'], dict(sourceType='image', imageId='img'))
        self.assertTrue(body['instanceOptions']['areLegacyImdsEndpointsDisabled'])
        self.assertTrue(body['isPvEncryptionInTransitEnabled'])
        self.assertNotIn('faultDomain', body)
        self.assertEqual(body['createVnicDetails'], dict(assignPublicIp=True, subnetId='subnet'))

    def test_no_hidden_replay(self):
        for status in (401, 429, 500, 503):
            with self.subTest(status=status), patch.object(
                    self.client.base_client, 'request', side_effect=error(status)) as req:
                with self.assertRaises((g.Halt, ServiceError)):
                    self.client.launch_instance(self.cloud.request('ad'), opc_retry_token='mock')
                req.assert_called_once()

    def test_config_permissions(self):
        with tempfile.TemporaryDirectory() as d:
            config = Path(d)/'profile'
            config.touch(mode=0o600)
            config.chmod(0o644)
            with self.assertRaises(g.Halt):
                g.api_config(config)

    def test_real_sdk_read_signatures(self):
        c = self.cloud
        # Run through the generated SDK methods with the HTTP boundary replaced.
        calls = [
            (c.identity, 'list_compartments', ['root'], dict(access_level='ANY', compartment_id_in_subtree=True)),
            (c.osp, 'list_subscriptions', [g.REGION, 'root'], {}),
            (c.compute, 'get_image_shape_compatibility_entry', ['img', g.SHAPE], {}),
            (c.storage, 'list_boot_volumes', [], dict(compartment_id='root')),
            (c.limits, 'list_limit_values', ['root', 'compute'], dict(name='standard-a1-core-count')),
            (c.limits, 'get_resource_availability', ['compute', 'standard-a1-core-count', 'root'],
             dict(availability_domain='ad1')),
            (c.work, 'list_work_requests', ['target'], {}),
            (c.network, 'get_internet_gateway', ['gw'], {})]
        for client, method, args, kw in calls:
            with self.subTest(method=method), patch.object(client.base_client, 'request') as req:
                getattr(client, method)(*args, **kw)
                req.assert_called_once()
                self.assertEqual(req.call_args.args[0].method, 'GET')
                self.assertIsInstance(client.retry_strategy, oci.retry.NoneRetryStrategy)


if __name__ == '__main__':
    unittest.main()
