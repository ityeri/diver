from pathlib import Path
import subprocess
import os

ENDPOINT = 'https://10.0.0.10:6443'

os.makedirs('./gen/nodes/', exist_ok=True)

subprocess.run([
    'talosctl', 'gen', 'config', 'diver-cluster', f'{ENDPOINT}',
    '--with-secrets', './gen/secrets.yaml',
    '--config-patch', '@./node-config/common.yaml',
    '--config-patch-control-plane', '@./node-config/controlplane.yaml',
    '--output-dir', './gen/',
    '--force'
])
subprocess.run([
    'talosctl', '--talosconfig', './gen/talosconfig', 'config', 'endpoint', '10.0.0.10'
])
subprocess.run([
    'talosctl', 'kubeconfig', '-n', '10.0.0.10', './gen/kubeconfig'
])

cp_patches = Path('./node-config/nodes/').glob('cp-*.yaml')
worker_patches = Path('./node-config/nodes/').glob('w-*.yaml')

for patch in cp_patches:
    node_name = patch.stem

    subprocess.run([
        'talosctl', 'machineconfig', 'patch', './gen/controlplane.yaml',
        '--patch', f'@{patch}',
        '-o', f'./gen/nodes/{node_name}.yaml'
    ])

for patch in worker_patches:
    node_name = patch.stem

    subprocess.run([
        'talosctl', 'machineconfig', 'patch', './gen/worker.yaml',
        '--patch', f'@{patch}',
        '-o', f'./gen/nodes/{node_name}.yaml'
    ])

