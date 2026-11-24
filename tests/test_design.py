import json
import sys
import tempfile
import unittest
from pathlib import Path

from softwarefactory import Factory
from PIL import Image

from softwarefactory.design.review import evaluate_view
from softwarefactory.design.browser import family_name
from softwarefactory.design.gate import accept_baseline
from softwarefactory.design.policy import configure, settings
from softwarefactory.process import git


class Team:
    criterion = 'La page affiche Factures'

    def __init__(self, scenario):
        self.scenario = scenario
        self.writes = 0
        self.reviews = 0

    def invoke(self, role, prompt, tree, output, deadline, lock_fd, model):
        if role == 'coordinator':
            proof = dict(id='title', criterion=self.criterion, owner='ui', baseline=None, expected='True',
                         command=[sys.executable, '-c', "from pathlib import Path; print('SFACTORY_OBSERVED', "
                                 "'<h1>Factures</h1>' in Path('index.html').read_text())"])
            return dict(question='', criteria=[self.criterion], tasks=[dict(id='ui', instructions='Afficher Factures',
                        files=['index.html'], depends_on=[])], proofs=[proof], checks=[])
        if role == 'worker':
            self.writes += 1
            style = ''
            text = ''
            if self.scenario == 'repair' and self.writes < 3:
                text = '<p>Votre espace financier</p>'
                if self.writes == 1:
                    style = 'p {font-family:monospace}'
            if self.scenario == 'choice':
                text = '<p>Rapprochement en cours</p>'
            if self.scenario == 'changed':
                style = 'h1 {color:blue}'
            (tree/'index.html').write_text('<style>body {font-family:sans-serif}' + style +
                                          '</style><main><h1>Factures</h1>' + text + '</main>')
            return 'ok'
        if role == 'design-reviewer':
            self.reviews += 1
            data = json.loads(prompt.split('\n')[-1])['texts']
            rows = []
            for key, item in data.items():
                decision = {'Votre espace financier': 'decorative', 'Rapprochement en cours': 'ambiguous'}
                rows.append(dict(id=key, decision=decision.get(item['text'], 'useful'), reason='Selon le contexte'))
            return dict(copy=rows, visualIssues=[])
        if role == 'diagnostician':
            return dict(tasks=['ui'], reason='Corriger la présentation')
        return dict(results=[dict(criterion=self.criterion, passed=True, evidence='Vérifié sur le rendu')])


class DesignTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        repo = self.root/'repo'
        repo.mkdir()
        git(repo, 'init', '-b', 'dev')
        (repo/'index.html').write_text('<h1>Accueil</h1>')
        git(repo, 'add', '.')
        git(repo, '-c', 'user.name=test', '-c', 'user.email=test@example.org', 'commit', '-m', 'initial')
        self.team = Team('repair')
        self.factory = Factory(self.root/'state', self.team)
        self.factory.register('boutique', repo, [['git', 'diff', '--exit-code']], attempts=3)
        self.policy = dict(views=[dict(id='factures', path='/', ready='h1')])
        spec = self.root/'design.json'
        spec.write_text(json.dumps(self.policy))
        self.profile = self.factory.store.profile('boutique')
        configure(self.factory.store, 'boutique', self.profile, spec)

    def run_job(self, source):
        return self.factory.run(self.factory.submit('boutique', 'Modifier les factures', source))

    def test_font_and_decorative_copy_go_back_to_worker_until_render_passes(self):
        result = self.run_job('repair')
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(3, self.team.writes)
        self.assertEqual(['failed', 'failed', 'passed'], [r['state'] for r in result['design']])
        self.assertIn('390 px', str(result['design'][0]['errors']))
        self.assertIn('Votre espace financier', str(result['design'][1]['errors']))
        self.assertEqual(2, self.team.reviews)
        report = json.loads(Path(result['design'][-1]['report']).read_text())
        self.assertEqual([390, 1440], [p['width'] for p in report['pages']])
        self.assertTrue(all(Path(p['image']).is_file() and len(p['fonts']) == 1 for p in report['pages']))
        self.assertEqual(result['candidate'], report['sha'])

    def test_human_decision_resumes_same_candidate_and_is_reused_by_project(self):
        self.team.scenario = 'choice'
        result = self.run_job('choice')
        self.assertEqual('clarify', result['state'])
        self.factory.answer(result['id'], 'garder')
        resumed = self.factory.run(result['id'])
        self.assertEqual('verified', resumed['state'], resumed['feedback'])
        self.assertEqual((1, 1, result['candidate']), (self.team.writes, resumed['attempt'], resumed['candidate']))
        self.assertEqual('verified', self.run_job('next')['state'])

    def test_only_explicit_baseline_enables_image_comparison(self):
        self.team.scenario = 'clean'
        result = self.run_job('clean')
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertIsNone(settings(self.factory.store, 'boutique', self.profile)['views'][0]['baseline'])
        report = json.loads(Path(result['design'][0]['report']).read_text())
        accept_baseline(self.factory.store, 'boutique', self.profile, report, self.policy['views'][0])
        self.assertEqual('verified', self.run_job('repeat')['state'])
        self.team.scenario = 'changed'
        changed = self.run_job('color')
        self.assertEqual('clarify', changed['state'])
        row = json.loads(Path(changed['design'][0]['report']).read_text())['pages'][0]
        self.assertTrue(Path(row['comparison']['diff']).is_file())

    def test_annotated_examples_are_frozen_and_sent_after_actual_captures(self):
        example = self.root/'example.jpg'
        Image.new('RGB', (12, 12), 'red').save(example)
        self.policy['references'] = [dict(image='example.jpg', kind='avoid', note='Le surtitre double le titre')]
        spec = self.root/'policy.json'
        spec.write_text(json.dumps(self.policy))
        policy = configure(self.factory.store, 'boutique', self.profile, spec)
        frozen = Path(policy['references'][0]['image'])
        original = frozen.read_bytes()
        Image.new('RGB', (12, 12), 'blue').save(example)
        self.assertEqual(original, frozen.read_bytes())
        pages = [dict(image=f'{w}.png', width=w, fonts=['Arial'], texts=[]) for w in [390, 1440]]
        def reviewer(prompt, images):
            self.assertEqual(['390.png', '1440.png', str(frozen)], images)
            self.assertIn('Le surtitre double le titre', prompt)
            return dict(copy=[], visualIssues=['Surtitre présent au-dessus de Factures'])
        errors, questions, _ = evaluate_view(self.policy['views'][0], pages, policy, {}, reviewer)
        self.assertEqual(['Surtitre présent au-dessus de Factures'], errors)
        self.assertFalse(questions)

    def test_font_weights_and_distinct_typefaces(self):
        self.assertEqual('Barlow', family_name('Barlow SemiBold', 'Barlow'))
        self.assertEqual('Barlow Condensed', family_name('Barlow Condensed', 'Barlow'))
        self.assertEqual('Times New Roman', family_name('Times New Roman', 'Barlow'))
