"""Public release hygiene scan for standalone Soil."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = [
    r'goodbid',
    r'tail0513ff',
    r'\bthalia\b',
    r'\bsofia\b',
    r'\bphil\b',
    r'\bkate\b',
    r'\bjustin\b',
    r'\bjosh\b',
    r'heathrowandrews@',
    r'/Users/thalia',
    r'~/\.bloom',
    r'\bLLC\b',
    r'ghp_[A-Za-z0-9]{12,}',
    r'gho_[A-Za-z0-9]{12,}',
    r'soil_[0-9a-f]{24,}',
]


class HygieneTests(unittest.TestCase):
    def test_no_private_names_paths_or_secrets(self):
        pattern = re.compile('|'.join(FORBIDDEN), re.I)
        hits = []
        for path in ROOT.rglob('*'):
            if not path.is_file() or '.git' in path.parts or '__pycache__' in path.parts:
                continue
            if path == Path(__file__).resolve():
                continue
            text = path.read_text(encoding='utf-8', errors='ignore')
            match = pattern.search(text)
            if match:
                hits.append(f'{path.relative_to(ROOT)}: {match.group(0)}')
        self.assertEqual(hits, [], 'Found private strings: ' + ', '.join(hits))

    def test_required_files_exist(self):
        for rel in ('LICENSE', 'README.md', 'SECURITY.md', 'CONTRIBUTING.md', 'soil.py', 'soil/store.py', 'soil/server.py', 'soil/stdio.py', 'soil/ui.html'):
            self.assertTrue((ROOT / rel).is_file(), f'Missing {rel}')


if __name__ == '__main__':
    unittest.main()
