from pathlib import Path
from tempfile import TemporaryDirectory

from labels import label
from preferences import load, save

with TemporaryDirectory() as temp:
    path = Path(temp) / 'preferences.json'
    assert load(path) == 'normal'
    save(path, 'compact')
    assert path.is_file()
    assert load(path) == 'compact'

assert label('compact') == 'Compact'
assert label('normal') == 'Normal'
print('Persistance et libellés vérifiés.')
