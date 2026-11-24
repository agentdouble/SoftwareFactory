import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('directory', type=Path)
parser.add_argument('--project', default='density-demo')
parser.add_argument('--model')
args = parser.parse_args()
repo = args.directory.expanduser().resolve()
shutil.copytree(Path(__file__).parent / 'density', repo, ignore=shutil.ignore_patterns('__pycache__'))
for cmd in (['init', '-b', 'main'], ['add', '.'], ['commit', '-m', 'Initial density app']):
    subprocess.run(['git', '-C', str(repo), *cmd], check=True, stdout=sys.stderr)
if subprocess.run([sys.executable, '-B', 'check.py'], cwd=repo, capture_output=True).returncode == 0:
    raise SystemExit('Le défaut attendu est absent du dépôt témoin.')
registration = ['sfactory', 'init', args.project, '--repo', str(repo), '--check', 'python3 -B check.py',
                '--protect', 'check.py', '--protect', 'probe.py', '--parallel', '2']
if args.model:
    registration.extend(['--model', args.model])
subprocess.run(registration, check=True, stdout=sys.stderr)
request = ('Répartis ces deux corrections indépendantes entre deux agents en parallèle. '
           'Dans preferences.py, save écrit la densité dans le fichier fourni et load la relit, '
           'avec normal par défaut pour un chemin inexistant. Dans labels.py, label renvoie '
           'Compact ou Normal pour les valeurs compact ou normal. Conserver les signatures existantes. Les scénarios rejouables sont fournis dans probe.py.')
result = subprocess.check_output(['sfactory', 'submit', args.project, request, '--source', 'demo:density'])
print(json.loads(result)['id'])
