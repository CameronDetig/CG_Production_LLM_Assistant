"""The backend's requirement files pin every package, and the Dockerfile agrees with them.

Run from the repo root:  python -m unittest tests.backend.test_requirements
Standard library only.
"""

import os
import re
import unittest

BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'backend')
PIN = re.compile(r'^([A-Za-z0-9_.-]+)(\[[^\]]+\])?==([^\s;#]+)$')


def requirement_lines(name):
    with open(os.path.join(BACKEND, name), encoding='utf-8') as f:
        for raw in f:
            line = raw.split(' #', 1)[0].strip()
            if line and not line.startswith('#') and not line.startswith('-'):
                yield line


def pins(name):
    return {PIN.match(line).group(1).lower().replace('_', '-'): PIN.match(line).group(3)
            for line in requirement_lines(name)}


class RequirementsTest(unittest.TestCase):
    def test_every_requirement_is_pinned_exactly(self):
        # Unpinned packages let the image, CI and local installs drift to different versions.
        for name in ('requirements.txt', 'requirements-dev.txt'):
            for line in requirement_lines(name):
                self.assertRegex(line, PIN, f'{name}: pin {line!r} with ==')

    def test_dockerfile_installs_the_pinned_huggingface_hub(self):
        # pip --target keeps a package already in the folder, so the Dockerfile's early
        # huggingface_hub install is the version the image ships.
        with open(os.path.join(BACKEND, 'Dockerfile'), encoding='utf-8') as f:
            match = re.search(r'pip install huggingface_hub==(\S+)', f.read())
        self.assertIsNotNone(match, 'the Dockerfile must pin huggingface_hub')
        self.assertEqual(match.group(1), pins('requirements.txt')['huggingface-hub'])

    def test_dev_requirements_include_the_runtime_ones(self):
        with open(os.path.join(BACKEND, 'requirements-dev.txt'), encoding='utf-8') as f:
            self.assertIn('-r requirements.txt', f.read())


if __name__ == '__main__':
    unittest.main()
