"""One local, serial OCI provisioning job. A successful or uncertain POST seals the job."""
import configparser
import contextlib
import datetime as dt
import email.utils
import fcntl
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import uuid

REGION = 'eu-frankfurt-1'
SHAPE = 'VM.Standard.A1.Flex'
MICRO = 'VM.Standard.E2.1.Micro'
WEEK = 7 * 86400
HOME = Path.home()
BASE = HOME / '.local/state/oci-a1-guard'
APP = HOME / '.local/lib/oci-a1-guard'
UNITS = HOME / '.config/systemd/user'
TIMER = 'oci-a1-guard.timer'
UTC = dt.timezone.utc
log = logging.getLogger('guard')


class Halt(Exception):
    """Only fixed, local diagnostic strings belong here."""


def require(ok, message):
    if not ok:
        raise Halt(message)


def private(path, directory=False):
    st = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(kind(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077,
            'Expected an owned, private directory (700) or regular file (600).')


def write(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextlib.contextmanager
def locked():
    private(BASE, True)
    with (BASE / 'lock').open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Halt('Worker busy. Stop the timer and wait for the in-flight call to finish.')
        yield


def save(s, phase, reason):
    s.update(phase=phase, reason=reason, saved=time.time())
    write(BASE / 'state.json', json.dumps(s, allow_nan=False))
    marker = BASE / 'active'
    if phase in ('ready', 'posting', 'verify'):
        if not marker.exists():
            write(marker, '')
    elif phase != 'checking':
        marker.unlink(missing_ok=True)
    log.info('%s | %s', phase, reason)


def read():
    private(BASE / 'state.json')
    return json.loads((BASE / 'state.json').read_text())


def ocid(value, kind):
    require(isinstance(value, str) and re.fullmatch(
        r'ocid1\.' + kind + r'\.oc1\.[a-z0-9-]*\.[a-zA-Z0-9_-]+', value), 'Invalid OCID.')
    return value


def api_config(path):
    private(path)
    ini = configparser.ConfigParser(interpolation=None)
    with path.open() as f:
        ini.read_file(f)
    cfg = dict(ini['DEFAULT'])
    require(set(cfg) == {'user', 'tenancy', 'fingerprint', 'key_file', 'region'}
            and cfg['region'] == REGION, 'Use a dedicated five-field DEFAULT API profile.')
    ocid(cfg['user'], 'user')
    ocid(cfg['tenancy'], 'tenancy')
    key = Path(cfg['key_file']).expanduser()
    require(key.is_absolute(), 'Use an absolute API key path.')
    private(key)
    cfg['key_file'] = str(key)
    return cfg


def sdk_env():
    for key in list(os.environ):
        if key.upper().startswith(('OCI_', 'OCI_CLI_')) or key.lower() in (
                'http_proxy', 'https_proxy', 'all_proxy', 'requests_ca_bundle',
                'curl_ca_bundle', 'sslkeylogfile'):
            del os.environ[key]
    os.environ['OCI_HEADER_PARSING_ERROR_MAX_RETRIES'] = '0'
    sdk_logger = logging.getLogger('oci')
    sdk_logger.handlers = [logging.NullHandler()]
    sdk_logger.propagate = False


def pages(fn, *args, **kw):
    items = []
    for _ in range(100):
        r = fn(*args, **kw)
        data = r.data if isinstance(r.data, list) else r.data.items
        require(isinstance(data, list), 'Missing list response.')
        items.extend(data)
        token = r.headers.get('opc-next-page')
        if not token:
            return items
        kw['page'] = token
    raise Halt('Incomplete pagination.')


def amount(value):
    require(type(value) in (float, int) and math.isfinite(value) and value >= 0,
            'Missing or invalid usage or limit.')
    return value


class Cloud:
    def __init__(self, c):
        sdk_env()
        import oci
        self.c = c
        self.stage = 'auth'
        no = oci.retry.NoneRetryStrategy()
        options = dict(retry_strategy=no, timeout=(5, 25))
        if c['profile']:
            cfg = api_config(Path(c['profile']))
            root = cfg['tenancy']
        else:
            class Principal(oci.auth.signers.InstancePrincipalsSecurityTokenSigner):
                def refresh_security_token(self):
                    # BaseClient would otherwise replay a 401 once.
                    raise Halt('Instance principal rejected. Check authentication.')
            signer = Principal(retry_strategy=no, federation_client_retry_strategy=no)
            require(signer.region == REGION, 'VPS is outside Frankfurt.')
            root = signer.tenancy_id
            cfg = {'region': REGION}
            options['signer'] = signer
        self.root = ocid(root, 'tenancy')
        require(root == c['root'], 'Wrong tenancy.')
        def client(cls):
            obj = cls(cfg, **options)
            obj.base_client.session.trust_env = False
            obj.base_client.session.max_redirects = 0
            return obj
        self.identity = client(oci.identity.IdentityClient)
        self.compute = client(oci.core.ComputeClient)
        self.network = client(oci.core.VirtualNetworkClient)
        self.storage = client(oci.core.BlockstorageClient)
        self.limits = client(oci.limits.LimitsClient)
        self.osp = client(oci.osp_gateway.SubscriptionServiceClient)
        self.usage = client(oci.usage_api.UsageapiClient)
        self.work = client(oci.work_requests.WorkRequestClient)

    def account(self, now, direct=False):
        self.stage = 'ListRegionSubscriptions'
        regions = pages(self.identity.list_region_subscriptions, self.root)
        require(len(regions) == 1 and regions[0].region_name == REGION
                and regions[0].is_home_region is True and regions[0].status == 'READY',
                'Require Frankfurt as the only subscribed region and ready home region.')
        if not direct:
            self.stage = 'OSP ListSubscriptions'
            plans = pages(self.osp.list_subscriptions, REGION, self.root)
            require(len(plans) == 1 and plans[0].plan_type == 'FREE_TIER'
                    and plans[0].upgrade_state in (None, 'PROMO')
                    and plans[0].time_plan_upgrade is None and plans[0].is_intent_to_pay is not True
                    and plans[0].time_start <= now - dt.timedelta(days=31),
                    'Cannot verify a mature, unupgraded FREE_TIER subscription.')
        self.stage = 'ListAvailabilityDomains'
        ads = sorted(x.name for x in pages(self.identity.list_availability_domains, self.root))
        require(len(set(ads)) == len(ads) == 3, 'Expected exactly three Frankfurt ADs.')
        return ads

    def shape_billing(self, ad):
        self.stage = 'ListShapes for the selected AD and image'
        shapes = pages(self.compute.list_shapes, self.c['target'], availability_domain=ad,
                       image_id=self.c['image'], shape=SHAPE)
        require(len(shapes) == 1 and shapes[0].shape == SHAPE and
                shapes[0].billing_type == 'LIMITED_FREE' and shapes[0].is_flexible is True,
                'Cannot verify a single LIMITED_FREE A1 Flex offering for this image and AD.')

    def history(self, now):
        from oci.usage_api.models import RequestSummarizedUsagesDetails
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        query = RequestSummarizedUsagesDetails(
            tenant_id=self.root, query_type='USAGE', granularity='DAILY',
            time_usage_started=day.replace(day=1), time_usage_ended=day + dt.timedelta(days=1),
            group_by=['skuName', 'skuPartNumber'])
        rows = pages(self.usage.request_summarized_usages, query)
        require(rows, 'Month-to-date Usage API report empty. Wait for usage data.')
        for row in rows:
            require(row.sku_name and row.sku_part_number and not row.is_forecast,
                    'Incomplete usage evidence.')
            require(not re.search(r'\bA1\b|Ampere', row.sku_name, re.I),
                    'Possible Ampere usage already reported this month.')
        require(31 * 24 * 2 <= 1500 and 31 * 24 * 12 <= 9000, 'Monthly budget exceeded.')

    def inventory(self, now, direct=False):
        self.stage = 'ListCompartments'
        children = pages(self.identity.list_compartments, self.root,
                         access_level='ANY', compartment_id_in_subtree=True)
        ids = [self.root]
        for x in children:
            if x.lifecycle_state != 'DELETED':
                require(x.lifecycle_state == 'ACTIVE', 'Compartment change in progress.')
                ids.append(x.id)
        require(self.c['target'] in ids, 'Target compartment missing.')
        disk = 0
        boots = 0
        micros = {}
        for cid in ids:
            for boot, list_disks in ((True, self.storage.list_boot_volumes),
                                     (False, self.storage.list_volumes)):
                self.stage = 'ListBootVolumes' if boot else 'ListVolumes'
                for volume in pages(list_disks, compartment_id=cid):
                    if volume.lifecycle_state != "TERMINATED":
                        require(volume.lifecycle_state == "AVAILABLE" and amount(volume.size_in_gbs) > 0,
                                "Changing or unknown storage inventory.")
                        disk += volume.size_in_gbs
                        boots += int(boot)
            self.stage = 'ListInstances'
            for vm in pages(self.compute.list_instances, cid):
                require(vm.display_name != self.c['name']
                        and (vm.freeform_tags or {}).get('a1-guard') != self.c['name'],
                        'Job identifier already present. Inspect OCI.')
                require(vm.shape and vm.lifecycle_state and not re.search(r'\.A1(?:\.|$)', vm.shape),
                        'Existing or recently terminated A1 instance, or unknown VM.')

                if direct and vm.lifecycle_state != 'TERMINATED':
                    require(vm.shape == MICRO and vm.lifecycle_state in ('RUNNING', 'STOPPED'),
                            'Expected only stable AMD Micro VMs in resource verification mode.')
                    vm_id = ocid(vm.id, 'instance')
                    require(vm_id not in micros and vm.time_created <= now,
                            'Duplicate or invalid AMD instance data.')
                    micros[vm_id] = vm.time_created
        if direct:
            require(len(micros) == 2 and boots >= 2,
                    'Expected exactly two existing AMD Micros and at least two boot volumes.')
            require(min(micros.values()) <= now - dt.timedelta(days=31),
                    'Cannot verify account age from the existing AMD instances.')
        require(0 < disk <= 150, "Cannot verify spare boot storage alongside existing VPS.")
        return disk, sorted(micros)

    def pending(self):
        rows = pages(self.work.list_work_requests, self.c['target'])
        return any(w.status not in ('SUCCEEDED', 'FAILED', 'CANCELED') for w in rows)

    def budget(self, ads, selected):
        # Tenancy-wide counters include consumption outside the launch compartment.
        for service, key, need in [('compute', 'standard-a1-core-count', 2),
                                   ('compute', 'standard-a1-memory-count', 12),
                                   ('block-storage', 'total-storage-gb', 50)]:
            self.stage = 'ListLimitValues ' + key
            limits = pages(self.limits.list_limit_values, self.root, service, name=key)
            scopes = {x.scope_type for x in limits}
            require(scopes in ({'REGION'}, {'AD'}) and all(x.name == key for x in limits),
                    'Unsupported or missing limit scope.')
            domains = ads if scopes == {'AD'} else [None]
            require(len(limits) == len(domains) and
                    {x.availability_domain for x in limits} == set(domains),
                    'Incomplete limit coverage.')
            used = 0
            for lim in limits:
                ad = lim.availability_domain
                kw = {'availability_domain': ad} if ad else {}
                def availability(cid):
                    return self.limits.get_resource_availability(service, key, cid, **kw).data
                self.stage = 'GetResourceAvailability ' + key
                root = availability(self.root)
                current = amount(root.used)
                if root.fractional_usage is not None:
                    current = max(current, amount(root.fractional_usage))
                used += current
                if ad in (None, selected):
                    local = root if self.root == self.c['target'] else availability(self.c['target'])
                    for counter in (root, local):
                        require(amount(counter.available) >= need and
                                (counter.fractional_availability is None or
                                 amount(counter.fractional_availability) >= need),
                                'Insufficient tenancy limit or compartment quota.')
                    require(amount(lim.value) >= current + need, 'Service limit insufficient.')
            if service == 'compute':
                require(used == 0, 'Tenancy already uses A1 resources.')
            else:
                require(used + need <= 200, 'Combined boot and block volume allowance exceeded.')
        return used

    def network_check(self):
        n = self.network
        self.stage = 'GetSubnet'
        subnet = n.get_subnet(self.c['subnet']).data
        require(subnet.id == self.c['subnet'] and subnet.availability_domain is None
                and subnet.lifecycle_state == 'AVAILABLE' and subnet.cidr_block
                and subnet.prohibit_public_ip_on_vnic is False
                and subnet.prohibit_internet_ingress is not True, 'Need a regional public IPv4 subnet.')
        self.stage = 'GetVcn'
        vcn = n.get_vcn(subnet.vcn_id).data
        self.stage = 'GetRouteTable'
        route = n.get_route_table(subnet.route_table_id).data
        require(vcn.lifecycle_state == route.lifecycle_state == 'AVAILABLE'
                and route.vcn_id == vcn.id == subnet.vcn_id, 'VCN or route table unavailable.')
        gateways = [r.network_entity_id for r in route.route_rules
                    if r.destination_type == 'CIDR_BLOCK' and r.destination == '0.0.0.0/0'
                    and r.network_entity_id.startswith('ocid1.internetgateway.')]
        require(len(gateways) == 1, 'Need one default IPv4 route through an internet gateway.')
        self.stage = 'GetInternetGateway'
        gw = n.get_internet_gateway(gateways[0]).data
        require(gw.vcn_id == vcn.id and gw.is_enabled is True
                and gw.lifecycle_state == 'AVAILABLE', 'Internet gateway unavailable.')
        return vcn.id

    def image(self):
        self.stage = 'GetImage'
        img = self.compute.get_image(self.c['image']).data
        require(img.id == self.c['image'] and img.compartment_id is None
                and img.lifecycle_state == 'AVAILABLE' and img.listing_type in (None, 'NONE')
                and re.fullmatch(r'Canonical-Ubuntu-24\.04-Minimal-aarch64-\d{4}\.\d{2}\.\d{2}-\d+',
                                 img.display_name)
                and 0 < amount(img.size_in_mbs) <= 50 * 1024, 'Image or default boot size unverified.')
        self.stage = 'GetImageShapeCompatibilityEntry'
        compat = self.compute.get_image_shape_compatibility_entry(img.id, SHAPE).data
        require(compat.shape == SHAPE and compat.image_id == img.id, 'Image incompatible.')
        return img.display_name

    def preflight(self, index, direct=False):
        now = dt.datetime.now(UTC)
        ads = self.account(now, direct)
        ad = ads[index % 3]
        self.stage = 'platform image'
        image = self.image()
        if direct:
            self.shape_billing(ad)
        self.stage = 'network'
        vcn = self.network_check()
        self.stage = 'RequestSummarizedUsages'
        self.history(now)
        self.stage = 'inventory'
        disk, micros = self.inventory(now, direct)
        self.stage = 'ListWorkRequests'
        require(not self.pending(), 'Pending compartment work. Inspect OCI.')
        self.stage = 'limits and quotas'
        used = self.budget(ads, ad)
        require(used == disk, "Storage totals disagree. Check volume visibility or delayed usage.")
        require(now.date() == dt.datetime.now(UTC).date(), 'UTC date changed during preflight.')
        return dict(ad=ad, ads=ads, image=image, vcn=vcn, used=used, micros=micros)

    def request(self, ad):
        from oci.core import models as m
        c = self.c
        return m.LaunchInstanceDetails(
            compartment_id=c['target'], availability_domain=ad, display_name=c['name'],
            shape=SHAPE, shape_config=m.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12),
            source_details=m.InstanceSourceViaImageDetails(image_id=c['image']),
            create_vnic_details=m.CreateVnicDetails(subnet_id=c['subnet'], assign_public_ip=True),
            is_pv_encryption_in_transit_enabled=True,
            instance_options=m.InstanceOptions(are_legacy_imds_endpoints_disabled=True),
            metadata={'ssh_authorized_keys': c['ssh']}, freeform_tags={'a1-guard': c['name']})

    def find(self):
        c = self.c
        matches = [vm for vm in pages(self.compute.list_instances, c['target'])
                   if vm.display_name == c['name'] or
                   (vm.freeform_tags or {}).get('a1-guard') == c['name']]
        pending = self.pending()
        require(len(matches) == 1, 'Unresolved launch. Pending work visible.' if pending else
                'Unresolved launch. Absence from lists is inconclusive. Inspect OCI Audit.')
        vm = matches[0]
        require(vm.shape == SHAPE and vm.display_name == c['name']
                and (vm.freeform_tags or {}).get('a1-guard') == c['name'], 'Conflicting instance.')
        return ocid(vm.id, 'instance')

    def address(self, instance):
        vm = self.compute.get_instance(instance).data
        if vm.lifecycle_state in ('PROVISIONING', 'STARTING'):
            return None
        require(vm.lifecycle_state == 'RUNNING' and vm.shape == SHAPE
                and vm.image_id == self.c['image'] and vm.shape_config.ocpus == 2
                and vm.shape_config.memory_in_gbs == 12
                and vm.instance_options.are_legacy_imds_endpoints_disabled is True
                and (vm.launch_options.is_encryption_in_transit_enabled is True or
                     (vm.launch_options.is_encryption_in_transit_enabled is None and
                      vm.launch_options.is_pv_encryption_in_transit_enabled is True)),
                'Created instance needs manual configuration or lifecycle review.')
        for a in pages(self.compute.list_vnic_attachments, self.c['target'], instance_id=instance):
            if a.lifecycle_state == 'ATTACHED':
                vnic = self.network.get_vnic(a.vnic_id).data
                if vnic.is_primary and vnic.public_ip:
                    require(vnic.subnet_id == self.c['subnet'], 'Unexpected primary subnet.')
                    return str(ipaddress.IPv4Address(vnic.public_ip))
        return None


def cooldown(headers, now):
    value = next((str(v).strip() for k, v in headers.items() if k.lower() == 'retry-after'), '0')
    try:
        if re.fullmatch('[0-9]+', value):
            delay = int(value)
        else:
            when = email.utils.parsedate_to_datetime(value)
            require(when.tzinfo is not None, 'Invalid Retry-After.')
            delay = max(0, math.ceil(when.timestamp() - now))
        require(delay <= 10 * 366 * 86400, 'Excessive Retry-After.')
        return delay
    except (ValueError, TypeError, OverflowError):
        raise Halt('Invalid Retry-After.')


def describe(e):
    if isinstance(e, Halt):
        return str(e)
    status = getattr(e, 'status', None)
    if type(status) is int and 100 <= status <= 599:
        return f'OCI HTTP {status}. Check IAM, limits, account and Audit.'
    return 'Unexpected SDK, local configuration or transport failure. Inspect OCI and local setup.'


def expired(s):
    now = time.time()
    return not (s['saved'] <= now < s['deadline'] <= s['start'] + WEEK
                and s['start'] <= now)


def verify(s, cloud):
    if not s.get('instance'):
        s['instance'] = cloud.find()
        save(s, 'verify', 'Found matching instance. Launch permanently disabled.')
    address = cloud.address(s['instance'])
    if address:
        s['ip'] = address
        save(s, 'done', 'Running. Public IPv4 ' + address)
    else:
        s['next'] = time.time() + 120
        save(s, 'verify', 'Launch accepted. Waiting for running instance and IPv4.')


def reconcile(s, cloud):
    try:
        verify(s, cloud)
    except Exception as e:
        if getattr(e, 'status', None) == 429:
            try:
                s['cooldown'] = time.time() + max(1800, cooldown(e.headers, time.time()))
            except Halt:
                s['blocked'] = True
        save(s, 'review', describe(e))


def failure(s, e, cloud):
    from oci.exceptions import ServiceError
    posted = s['phase'] == 'posting'
    if isinstance(e, ServiceError):
        if e.status == 429 and e.code != 'TooManyRequests':
            try:
                s['cooldown'] = time.time() + max(1800, cooldown(e.headers, time.time()))
            except Halt:
                s['blocked'] = True
            save(s, 'review', 'Unexpected throttle response. Review account.')
            return
        if e.status == 429:
            if posted:
                s.pop('token')
            s['throttles'] += 1
            try:
                delay = cooldown(e.headers, time.time())
            except Halt:
                s['blocked'] = True
                save(s, 'review', 'Unusable Retry-After. Manual OCI review required.')
                return
            s['next'] = time.time() + max(delay, 900 * 2 ** s['throttles']) + secrets.randbelow(121)
            s['cooldown'] = s['next']
            if s['throttles'] >= 3:
                save(s, 'review', 'Third throttle. Manual approval required after cooldown.')
            else:
                save(s, 'ready', 'Throttled. Backing off.')
            return
        if posted and e.status == 500 and e.code in ('InternalError', 'OutOfHostCapacity') and (
                re.fullmatch(r'out of host capacity\.?', e.message.strip(), re.I)):
            s.pop('token')
            s['next'] = time.time() + 900 + secrets.randbelow(121)
            save(s, 'ready', 'Out of host capacity. Rotate on next attempt.')
            return
        if posted and e.status in (400, 401, 402, 403, 404, 405, 412, 422):
            s.pop('token')
    if posted and 'token' in s and not isinstance(e, Halt) and (
            not isinstance(e, ServiceError) or e.status in (408, 409) or e.status >= 500):
        save(s, 'review', 'Uncertain launch. No replay. Reconciling read-only.')
        reconcile(s, cloud)
        return
    stage = 'launch' if posted else getattr(cloud, 'stage', 'authentication')
    save(s, 'review', stage + ' | ' + describe(e))


def tick(s):
    if s['phase'] == 'checking':
        save(s, 'review', 'Interrupted preflight. Inspect and resume.')
        return
    if s['phase'] not in ('ready', 'posting', 'verify'):
        return
    if expired(s) or (BASE / 'stop').exists():
        save(s, 'paused', 'Stopped, clock changed or seven-day approval expired.')
        return
    if s['phase'] != 'posting' and time.time() < s['next']:
        return
    if s.get('instance') or s.get('token') or s['phase'] != 'ready':
        try:
            reconcile(s, Cloud(s['config']))
        except Exception as e:
            save(s, 'review', describe(e))
        return
    cloud = None
    # Loss of power mid-preflight is safe. A fresh approval is required.
    save(s, 'checking', 'Read-only preflight. If interrupted, inspect and resume.')
    try:
        method = s.get('verification', 'osp')
        require(method in ('osp', 'resources'), 'Unknown verification method.')
        direct = method == 'resources'
        if direct:
            require(s.get('console_confirmed_at') == s['start'] and len(s.get('micros', [])) == 2,
                    'Renew explicit Console confirmation.')
        cloud = Cloud(s['config'])
        plan = cloud.preflight(s['attempts'], direct)
        if direct:
            require(plan['micros'] == s['micros'], 'AMD inventory changed since approval.')
        require(plan['ads'] == s['ads'] and plan['vcn'] == s['vcn'], 'Network or AD set changed.')
        request = cloud.request(plan['ad'])
        require(not expired(s) and not (BASE / 'stop').exists(), 'Approval expired or stopped.')
        s.update(token=str(uuid.uuid4()), attempts=s['attempts'] + 1,
                 next=time.time() + 900 + secrets.randbelow(121))
        save(s, 'posting', f"Attempt {s['attempts']} in AD {(s['attempts'] - 1) % 3 + 1}")
        if expired(s) or (BASE / 'stop').exists():
            s.pop('token')
            save(s, 'paused', 'Stopped before launch.')
            return
        response = cloud.compute.launch_instance(request, opc_retry_token=s['token'])
    except Exception as e:
        failure(s, e, cloud)
        return
    try:
        s['instance'] = ocid(response.data.id, 'instance')
    except Exception:
        reconcile(s, cloud)
        return
    s['next'] = time.time() + 60
    save(s, 'verify', 'Launch accepted. All further launches disabled.')


def configure():
    print('Use a dedicated identity. Leave profile empty for this VPS instance principal.')
    profile = input('Absolute path of private API config [instance principal]: ').strip()
    if profile:
        require(Path(profile).is_absolute(), 'Use an absolute profile path.')
        api_config(Path(profile))
    root = ocid(input('Tenancy OCID: ').strip(), 'tenancy')
    target = input('Launch compartment OCID [tenancy root]: ').strip()
    if target:
        ocid(target, 'compartment')
    subnet = ocid(input('Regional public subnet OCID: ').strip(), 'subnet')
    print('Select the Frankfurt Always Free platform image from the Console and compare with')
    print('https://docs.oracle.com/en-us/iaas/images/ubuntu-2404/')
    image = ocid(input('Ubuntu 24.04 Minimal aarch64 image OCID: ').strip(), 'image')
    path = Path(input('Existing OpenSSH public key file (.pub): ').strip()).expanduser()
    require(path.suffix == '.pub' and path.stat().st_size <= 16384, 'Expected one SSH public key.')
    data = path.read_text().strip()
    require(len(data.splitlines()) == 1 and data.startswith(('ssh-rsa ', 'ssh-ed25519 ', 'ecdsa-sha2-')),
            'Invalid SSH public key.')
    key = ' '.join(data.split()[:2])
    fingerprint(key)
    return dict(config=dict(root=root, target=target or root, subnet=subnet, image=image,
                            ssh=key, profile=profile, name='a1-guard-' + uuid.uuid4().hex),
                attempts=0, throttles=0, next=0)


def fingerprint(key):
    r = subprocess.run(['ssh-keygen', '-lf', '-'], input=key + '\n', capture_output=True, text=True)
    require(r.returncode == 0, 'Invalid SSH key. Check ssh-keygen.')
    return r.stdout.split()[1]


def systemctl(*args):
    subprocess.run(['systemctl', '--user', *args], check=True)


def approval(s, dry=False, direct=False):
    c = s['config']
    require(not (s.get('token') or s.get('instance') or s.get('blocked')),
            'Job sealed. Use reconcile for read-only inspection.')
    require(time.time() >= s.get('cooldown', 0), 'Wait for throttle cooldown.')
    if direct:
        require(s['phase'] in ('paused', 'review'), 'Stop the schedule before changing verification.')
        print('Resource checks use the Console for account status. No OSP subscription lookup.')
    if not dry:
        require(s['phase'] != 'ready', 'Already active. Stop before renewing.')
    cloud = None
    try:
        cloud = Cloud(c)
        plan = cloud.preflight(s['attempts'], direct)
    except Exception as e:
        if getattr(e, 'status', None) == 429:
            try:
                wait = cooldown(e.headers, time.time())
            except Halt:
                s['blocked'] = True
                wait = WEEK
            s['cooldown'] = s['next'] = max(s['next'], time.time() + max(1800, wait))
            save(s, 'review', 'Throttled during manual checks. Review after cooldown.')
        elif s['phase'] == 'ready':
            save(s, 'review', describe(e))
        print('Check failed during', getattr(cloud, 'stage', 'authentication'))
        raise
    if direct:
        print(f"Two AMD Micros verified. A1 LIMITED_FREE in {plan['ad']}.")
        print(f"Existing disks {plan['used']} GB + 50 GB reserved = {plan['used'] + 50} GB of 200 GB.")
        if dry:
            print('Resource dry run passed. Account status still needs Console confirmation.')
            print('Scheduling remains off. Review with ~/.local/bin/a1-guard approve-resources')
            return
    print(f"""
{c['name']} in {REGION} | {SHAPE} | 2 OCPUs | 12 GB
{plan['image']}  {c['image']}
Tenancy {c['root']}   Target {c['target']}
VCN {plan['vcn']}   Subnet {c['subnet']}
ADs {', '.join(plan['ads'])}   Oracle selects fault domain
SSH {fingerprint(c['ssh'])}   Auth {'API profile' if c['profile'] else 'instance principal'}
Primary public IPv4 | IMDSv2 required | boot in-transit encryption
Default boot size and performance | {plan['used']} GB used + 50 GB reserved against 200 GB
One attempt every 15-17 minutes plus scheduling delay, up to 7 days.
No changes to existing resources. A launch creates a boot disk, primary VNIC and ephemeral IP.
""")
    if dry:
        print('Dry run passed. No instance launch requested.')
        return
    print('Confirm in the Console and current Oracle terms before approving:')
    print('• Trial ended, unupgraded Free Tier, this exact image and IP are free, no other A1 use')
    print('  this month (including delayed reports), no pending changes or other resource creators.')
    print('• Allowances still cover 1,500 OCPU-hours, 9,000 GB-hours and 200 GB storage.')
    print('• IAM has complete inventory visibility. Existing firewall and SSH access are appropriate.')
    print('• You accept remaining billing, security and account risks. Verify the terms at')
    print('  https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm')
    if direct:
        print('Manual plan verification replaces the OSP plan lookup for this window.')
        print('Check this tenancy in the OCI Console now. Stop if paid, on trial, upgrading,')
        print('unclear or lacking visibility. A shape label alone cannot confirm free usage.')
        print('Confirm both Micros are yours, no A1 use this month and no competing changes.')
        if input('Type ALWAYS FREE only if the Console confirms an unupgraded post-trial account: ') != 'ALWAYS FREE':
            print('No approval granted.')
            return
    if input('Type APPROVE to enable launches, or press Enter to leave stopped: ') != 'APPROVE':
        print('No new approval granted.')
        return
    linger = subprocess.check_output(['loginctl', 'show-user', str(os.getuid()), '-p', 'Linger',
                                      '--value'], text=True).strip()
    if linger != 'yes':
        print('Enabling user lingering so the timer can run after reboot and logout.')
        subprocess.run(['sudo', 'loginctl', 'enable-linger', str(os.getuid())], check=True)
    now = time.time()
    s.update(verification='resources' if direct else 'osp',
             console_confirmed_at=now if direct else None, micros=plan['micros'],
             start=now, deadline=now + WEEK, ads=plan['ads'], vcn=plan['vcn'], throttles=0,
             next=max(s['next'], now + secrets.randbelow(121)))
    (BASE / 'stop').unlink(missing_ok=True)
    try:
        systemctl('enable', '--now', TIMER)
        save(s, 'ready', 'Approved for at most seven days.')
    except Exception:
        save(s, 'paused', 'Timer activation failed.')
        raise
    print('Enabled. Check ~/.local/bin/a1-guard status')


def status(s):
    print(s['config']['name'], '|', s['phase'], '|', s['reason'])
    if (BASE / 'stop').exists():
        print('Local stop requested.')
    if s.get('cooldown', 0) > time.time():
        print('Cooldown until', dt.datetime.fromtimestamp(s['cooldown'], UTC).isoformat())
    if s.get('verification') == 'resources':
        print('Plan verification by operator in Console. Renew with approve-resources.')
    print('Launch calls attempted:', s['attempts'], '| Throttles:', s['throttles'])
    for k in ('next', 'deadline'):
        if s.get(k) and s['phase'] != 'done':
            print(k, dt.datetime.fromtimestamp(s[k], UTC).isoformat())
    if s.get('instance'):
        print('Instance', s['instance'], '| Public IPv4', s.get('ip', 'pending or unavailable'))
    if s.get('token') and not s.get('instance'):
        print('Unresolved submission. Reconcile only. Never reset state to retry.')


def main(cmd):
    os.umask(0o077)
    private(BASE, True)
    handler = RotatingFileHandler(BASE / 'events.log', maxBytes=256 * 1024, backupCount=4)
    formatter = logging.Formatter('%(asctime)sZ %(message)s')
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    if cmd in ('stop', 'uninstall'):
        write(BASE / 'stop', '')
        systemctl('disable', '--now', TIMER)
    with locked():
        exists = (BASE / 'state.json').exists()
        if cmd == 'setup':
            if exists:
                old = read()
                require(old['attempts'] == 0 and old['phase'] in ('paused', 'review')
                        and not old.get('blocked') and time.time() >= max(old['next'], old.get('cooldown', 0)),
                        'Existing job. Use status, resume or reconcile.')
            s = configure()
            save(s, 'paused', 'Setup complete. Awaiting approval.')
            approval(s)
            return
        if cmd == 'uninstall':
            if exists:
                s = read()
                if s['phase'] not in ('done', 'review'):
                    save(s, 'paused', 'Uninstalled.')
            print('Removing user program, venv and timer. Keeping private state and audit logs.')
            import shutil
            for suffix in ('timer', 'service'):
                (UNITS / ('oci-a1-guard.' + suffix)).unlink(missing_ok=True)
            systemctl('daemon-reload')
            (HOME / '.local/bin/a1-guard').unlink(missing_ok=True)
            shutil.rmtree(APP)
            return
        require(exists, 'Run setup first.')
        s = read()
        if cmd == 'tick':
            tick(s)
        elif cmd == 'status':
            status(s)
        elif cmd in ('check-resources', 'approve-resources'):
            approval(s, dry=cmd == 'check-resources', direct=True)
        elif cmd in ('dry-run', 'resume'):
            approval(s, cmd == 'dry-run')
        elif cmd == 'stop':
            if s['phase'] not in ('done', 'review'):
                save(s, 'paused', 'Stopped by operator.')
            status(s)
        elif cmd == 'reconcile':
            require(s.get('token') or s.get('instance'), 'No submitted job to reconcile.')
            if s['phase'] != 'done':
                require(not s.get('blocked') and time.time() >= s.get('cooldown', 0), 'Wait for cooldown.')
                reconcile(s, Cloud(s['config']))
            status(s)
        else:
            raise Halt('Use setup, dry-run, check-resources, approve-resources, status, stop, resume, reconcile or uninstall.')


if __name__ == '__main__':
    try:
        main(sys.argv[1] if len(sys.argv) == 2 else 'status')
    except (EOFError, KeyboardInterrupt):
        print('Input interrupted. Check status.', file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print(describe(error), file=sys.stderr)
        sys.exit(1)
