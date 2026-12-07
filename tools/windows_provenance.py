"""Bind a staged Windows payload to its actual source and build evidence."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess


def stamp(root: Path, stage: Path, environment: dict) -> dict:
    commit = subprocess.check_output(
        ['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('Windows build requires a full Git source commit')
    dirty = bool(subprocess.check_output(
        ['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=normal']))
    path = stage / 'server/release-provenance.json'
    value = json.loads(path.read_text(encoding='utf-8'))
    version = (root / 'VERSION').read_text(encoding='utf-8').strip()
    if value['version'] != version:
        raise ValueError('Windows payload and source version differ')
    quality_run = None
    if environment.get('GITHUB_ACTIONS') == 'true':
        if dirty:
            raise ValueError('CI Windows payload requires a clean source tree')
        if environment.get('GITHUB_EVENT_NAME') == 'workflow_run':
            event = json.loads(Path(environment['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
            parent = event['workflow_run']
            if (parent.get('name') != 'Release' or parent.get('conclusion') != 'success'
                    or parent.get('head_sha') != commit
                    or parent.get('head_branch') != 'v' + version):
                raise ValueError('Windows payload does not match its completed Release source')
            quality_run = (int(parent['id']), int(parent['run_attempt']))
        elif environment.get('GITHUB_WORKFLOW') == 'Release':
            quality_run = (int(environment['GITHUB_RUN_ID']),
                           int(environment['GITHUB_RUN_ATTEMPT']))
    value.update(source_commit=commit, source_tree_dirty=dirty,
                 source_kind='github-actions-windows' if quality_run else 'local-windows-build',
                 candidate_only=quality_run is None, production_deployed=False,
                 signed=False, frontend_rebuilt=True, release_id='v' + version)
    if environment.get('GITHUB_RUN_ID'):
        value['build_run_id'] = int(environment['GITHUB_RUN_ID'])
        value['build_run_attempt'] = int(environment['GITHUB_RUN_ATTEMPT'])
    if quality_run:
        value.update(quality_source_commit=commit, quality_run_id=quality_run[0],
                     quality_run_attempt=quality_run[1])
    # Windows rebuilds its own static export instead of downloading the Linux
    # quality artifact. Do not claim the two byte streams are interchangeable.
    value.pop('quality_frontend_artifact', None)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n',
                    encoding='utf-8', newline='\n')
    return value


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--stage', required=True, type=Path)
    args = parser.parse_args()
    result = stamp(args.root, args.stage, dict(os.environ))
    print(json.dumps({key: result.get(key) for key in
                      ('version', 'source_commit', 'candidate_only', 'build_run_id', 'quality_run_id')}))
