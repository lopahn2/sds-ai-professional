"""Allow only workloads registered for Application."""
import json
from pathlib import Path

if __package__.startswith('liveprobe.'):
    from ..app.application.catalog import application_catalog_sha, application_profiles
    from ..app.application.source_proof import digest, manifest_image, registered_manifest, same_manifest
else:
    from app.application.catalog import application_catalog_sha, application_profiles
    from app.application.source_proof import digest, manifest_image, registered_manifest, same_manifest


class Registry:
    def __init__(self, root):
        self.root = Path(root).resolve()
        raw = (self.root / 'deploy/samsung/system-catalog.json').read_bytes()
        self.catalog = json.loads(raw)
        self.images = json.loads((self.root / 'deploy/samsung/images.json').read_bytes())
        document = json.loads((self.root / 'deploy/samsung/application-profiles.json').read_bytes())
        self.catalog_sha256 = application_catalog_sha(raw, document)
        _, self.dev_only, self.profiles = application_profiles(self.catalog, document)
        if self.images.keys() != self.catalog['service_to_system'].keys():
            raise ValueError('profile_catalog_mismatch')
        for service, image in self.images.items():
            manifest_image(image, self.profiles[service]['image_repository'])

    def get(self, service, profile_id=None):
        if service not in self.profiles:
            raise ValueError('unregistered_service')
        p = self.profiles[service]
        if profile_id is not None and profile_id != p['id']:
            raise ValueError('unregistered_profile')
        return p

    def services_for(self, environment):
        return [service for service in self.profiles if environment == 'dev' or service not in self.dev_only]

    def target(self, target):
        p = self.get(target['service'])
        if (target['environment'] not in self.catalog['environments'] or target.get('system', p['system']) != p['system'] or
                (p['service'] in self.dev_only and target['environment'] != 'dev')):
            raise ValueError('target_group_mismatch')
        return p
