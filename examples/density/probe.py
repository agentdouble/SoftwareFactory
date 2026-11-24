import argparse
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from labels import label
from preferences import load, save


def observe(case):
    if case.endswith('-label'):
        return label(case.removesuffix('-label'))
    with TemporaryDirectory() as temp:
        path = Path(temp) / 'preferences.json'
        if case == 'default':
            return load(path)
        save(path, 'compact')
        read = 'from preferences import load; from pathlib import Path; import sys; print(load(Path(sys.argv[1])))'
        return subprocess.check_output([sys.executable, '-B', '-c', read, str(path)], text=True).strip()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('case', choices=['persist', 'default', 'compact-label', 'normal-label'])
    print('SFACTORY_OBSERVED', observe(parser.parse_args().case))
