"""Durable image brief and validation evidence shared by Studio stages."""
import base64
import hashlib
import json
from pathlib import Path


def save_design_context(root, brief, images):
    folder = Path(root) / '.studio' / 'design'
    folder.mkdir(parents=True, exist_ok=True)
    references = []
    for image in images or []:
        raw = base64.b64decode(image.data, validate=True)
        name = hashlib.sha256(raw).hexdigest() + ('.png' if image.mime == 'image/png' else '.jpg')
        (folder / name).write_bytes(raw)
        references.append({'file': name, 'name': image.name, 'mime': image.mime})
    (folder / 'brief.json').write_text(json.dumps({'brief': brief, 'references': references},
                                                indent=2, ensure_ascii=False), encoding='utf-8')


def deployment_issues(root):
    """A mapped project must be the exact design/config that passed simulation."""
    from designer.ide.modbus_check import fingerprint
    from designer.model.project import DesignerProject
    root = Path(root)
    if not (root / 'project.edsui').is_file():
        return []
    try:
        project = DesignerProject.load(str(root / 'project.edsui'))
        required = {tag for tag in project.required_tags() if tag.startswith('mb.')}
        if not required:
            return []
        cfg = json.loads((root / 'hwd.json').read_text(encoding='utf-8'))
        missing = required - set(cfg.get('modbus', {}).get('tags', {}))
        if missing:
            return ['Modbus map is missing tags: ' + ', '.join(sorted(missing))]
        report = json.loads((root / '.studio' / 'modbus-test.json').read_text(encoding='utf-8'))
        if report.get('status') != 'passed' or report.get('fingerprint') != fingerprint(root):
            return ['Design or hardware map changed: run Test against PLC again before deployment.']
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return ['Modbus validation is incomplete. Generate the map and run Test against PLC: ' + str(exc)]
    return []
