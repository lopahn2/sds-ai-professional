"""서명된 값이라고 가정하지 않고 등록된 안전 메타데이터만 읽는 카탈로그."""
import hashlib
import json
import re
from pathlib import Path

NAME = re.compile(r'[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?')


def catalog_services(catalog):
    """등록 파일의 서비스 → 업무 시스템 대응과 dev에서만 고치는 서비스."""
    services, dev_only = catalog['service_to_system'], catalog.get('dev_only_services', [])
    if (not isinstance(services, dict) or not services or catalog['environments'] != ['dev', 'prd'] or
            any(not isinstance(name, str) or not NAME.fullmatch(name) for pair in services.items() for name in pair)):
        raise ValueError('service_catalog_mismatch')
    if not isinstance(dev_only, list) or not set(dev_only) <= services.keys():
        raise ValueError('unregistered_dev_only_service')
    return dict(services), frozenset(dev_only)


LEGACY_JAVA_PREFIXES = ('io.liveprobe.',)


def container_name(profile):
    return profile.get('container', profile['service'])


def java_package_prefixes(profile):
    defaults = LEGACY_JAVA_PREFIXES if profile['language'] == 'java' else ()
    return tuple(profile.get('java_package_prefixes', defaults))


def application_profiles(catalog, document):
    """Validate the registered services before Application uses them."""
    services, dev_only = catalog_services(catalog)
    records = document['profiles']
    profiles = {profile['service']: profile for profile in records}
    if len(records) != len(profiles) or profiles.keys() != services.keys():
        raise ValueError('profile_catalog_mismatch')
    ids = set()
    for service, profile in profiles.items():
        if profile['system'] != services[service]:
            raise ValueError('profile_system_mismatch')
        profile_id = profile['id']
        if (not isinstance(profile_id, str) or not profile_id or profile_id in ids or
                profile['language'] not in ('java', 'node', 'python', 'domain') or
                service not in profile['affected_services'] or
                any(item not in services or (item in dev_only) != (service in dev_only)
                    for item in profile['affected_services'])):
            raise ValueError('invalid_profile')
        container = container_name(profile)
        if not isinstance(container, str) or not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', container):
            raise ValueError('invalid_profile_container')
        prefixes = profile.get('java_package_prefixes')
        if prefixes is not None and (profile['language'] != 'java' or not isinstance(prefixes, list)
                or not prefixes or any(not isinstance(prefix, str) or not re.fullmatch(
                    r'(?:[A-Za-z_$][\w$]*\.)+', prefix) for prefix in prefixes)):
            raise ValueError('invalid_java_package_prefixes')
        verification = profile.get('verification') or {}
        if verification.get('kind') == 'fixture_read' and (
                service not in dev_only or verification.get('method') != 'GET'
                or not re.fullmatch(r'/api/[a-z0-9/-]{1,100}/verify', str(verification.get('path')))):
            raise ValueError('invalid_fixture_verification')
        ids.add(profile_id)
    return services, dev_only, profiles


def application_catalog_sha(raw):
    return hashlib.sha256(raw).hexdigest()


def runtime_catalog():
    from .settings import ApplicationSettings

    return Catalog(ApplicationSettings.from_env())


class Catalog:
    def __init__(self, settings):
        self.sha256 = hashlib.sha256(b'').hexdigest()
        self.profiles = {}
        self.configured = False
        self.dependencies = {}
        self.services = {}
        self.dev_only = frozenset()
        self.systems = []
        try:
            if not settings.catalog_file or not settings.profiles_file:
                raise ValueError()
            raw = Path(settings.catalog_file).read_bytes()
            catalog = json.loads(raw)
            document = json.loads(Path(settings.profiles_file).read_text())
            services, dev_only, self.profiles = application_profiles(catalog, document)
            self.sha256 = application_catalog_sha(raw)
            self.dependencies = catalog.get('dependencies', {})
            self.services = services
            self.dev_only = dev_only
            self.systems = sorted(set(services.values()))
            self.configured = True
        except (OSError, ValueError, TypeError, KeyError):
            self.profiles = {}

    def missing_controller_test(self, service):
        """The controller test a profile requires before dev UI QA: {path, cases, expectations_ko} under `controller_test`."""
        from .safety import safe_source_path

        profile = self.profiles.get(service) or {}
        registered = profile.get('controller_test')
        if not self.configured or not isinstance(registered, dict):
            return None
        path, cases, expectations = (registered.get(key) for key in ('path', 'cases', 'expectations_ko'))
        if (not safe_source_path(path) or not path.startswith((profile.get('test_root') or '\0') + '/') or
                not cases or not expectations):
            return None
        return {'reason': 'qa_tests_missing', 'service': service, 'profile_id': profile['id'],
                'test_file': path, 'test_cases': list(cases), 'expectations_ko': list(expectations),
                'instruction': 'Add the registered controller test at test_file in the service source. '
                               'Implement the specified business assertions using isolated test fixtures.'}

    def public(self):
        return {'systems': self.systems, 'services': [{'service': service, 'system': system,
            'profile_id': self.profiles.get(service, {}).get('id'),
            'affected_services': self.profiles.get(service, {}).get('affected_services', [])}
            for service, system in self.services.items()], 'environments': ['dev', 'prd'], 'historical_environments': ['dev', 'prd'],
            'catalog_sha256': self.sha256, 'profiles_configured': self.configured}
