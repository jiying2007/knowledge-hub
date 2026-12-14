import hashlib
import json

from tools.codex_assets.knowledge_hub.common import repository_root


def test_provider_runtime_manifest_covers_exact_executable_source_bytes():
    root = repository_root()
    manifest = json.loads((root / 'registry/provider-runtime-files.json').read_text())
    assert manifest['schema_version'] == 1
    assert manifest['inventory_roots'] == ['tools']
    entries = manifest['files']
    actual = set()
    for path in (root / 'tools').rglob('*'):
        if '__pycache__' in path.parts:
            continue
        assert not path.is_symlink(), path
        if path.is_file() and (path.suffix in {'.py', '.sh'} or path.stat().st_mode & 0o111):
            actual.add(path.relative_to(root).as_posix())
    assert actual == {name for name in entries if name.startswith('tools/')}
    for name, expected in entries.items():
        path = root / name
        assert path.is_file() and not path.is_symlink(), name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected, name
