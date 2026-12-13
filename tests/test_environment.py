from unittest import TestCase

from packaging.tags import Tag

from proviso.environment import TargetEnvironment

MARKERS = {'sys_platform': 'linux', 'python_version': '3.12'}


class TestTargetEnvironment(TestCase):
    def test_no_tags(self):
        environment = TargetEnvironment(MARKERS)
        self.assertEqual(MARKERS, environment.markers)
        self.assertIsNone(environment.tags)

    def test_markers_copied(self):
        markers = dict(MARKERS)
        environment = TargetEnvironment(markers)
        markers['sys_platform'] = 'win32'
        self.assertEqual('linux', environment.markers['sys_platform'])

    def test_string_tags_in_order(self):
        environment = TargetEnvironment(
            MARKERS,
            [
                'cp312-cp312-manylinux_2_41_x86_64',
                'cp312-abi3-musllinux_1_2_x86_64',
                'py3-none-any',
            ],
        )
        self.assertEqual(
            (
                Tag('cp312', 'cp312', 'manylinux_2_41_x86_64'),
                Tag('cp312', 'abi3', 'musllinux_1_2_x86_64'),
                Tag('py3', 'none', 'any'),
            ),
            environment.tags,
        )

    def test_tag_objects(self):
        tags = [Tag('py3', 'none', 'any'), Tag('cp312', 'cp312', 'win_amd64')]
        environment = TargetEnvironment(MARKERS, iter(tags))
        self.assertEqual(tuple(tags), environment.tags)
        self.assertIs(tags[0], environment.tags[0])

    def test_mixed_and_empty(self):
        environment = TargetEnvironment(
            MARKERS, ['py3-none-any', Tag('cp312', 'cp312', 'win_amd64')]
        )
        self.assertEqual(
            (Tag('py3', 'none', 'any'), Tag('cp312', 'cp312', 'win_amd64')),
            environment.tags,
        )
        self.assertEqual((), TargetEnvironment(MARKERS, []).tags)

    def test_repr(self):
        self.assertEqual(
            "TargetEnvironment({'sys_platform': 'linux', "
            "'python_version': '3.12'}, None)",
            repr(TargetEnvironment(MARKERS)),
        )
