"""Jobs CLI discoverability: help on every operation; location options after it."""
import argparse
from pathlib import Path
import unittest

from cmw.cli import build_parser


def subcommands(parser):
    return [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]


class JobsCliOptionTests(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser()
        self.jobs = subcommands(self.parser)[0].choices['jobs']

    def parse(self, *argv):
        return self.parser.parse_args(['jobs', *argv])

    def test_every_operation_and_nested_operation_has_help(self):
        missing, pending = [], [((), self.jobs)]
        while pending:
            path, parser = pending.pop()
            for group in subcommands(parser):
                for listed in group._choices_actions:
                    if not (listed.help or '').strip():
                        missing.append(' '.join(path + (listed.dest,)))
                    pending.append((path + (listed.dest,), group.choices[listed.dest]))
        self.assertEqual(missing, [])
        self.assertIn('Bounded Sharing', self.jobs.format_help())
        self.assertIn('cmw jobs status --state DIR', self.jobs.format_help())

    def test_location_options_may_follow_the_operation(self):
        cases = {
            ('status',): (None, None, None),
            ('--state', '/a', 'status'): (Path('/a'), None, None),
            ('status', '--state', '/b'): (Path('/b'), None, None),
            ('--state', '/a', 'status', '--state', '/b'): (Path('/b'), None, None),
            ('--node', 'n1', 'show', 'J1.1', '--queue', 'q1'): (None, 'n1', 'q1'),
            ('show', 'J1.1', '--node', 'n2', '--nodes-config', '/c'): (None, 'n2', None),
            ('catalogue', 'show', 'J1', '--state', '/d'): (Path('/d'), None, None),
        }
        for argv, (state, node, queue) in cases.items():
            with self.subTest(argv=argv):
                parsed = self.parse(*argv)
                self.assertEqual((parsed.state, parsed.node, parsed.queue), (state, node, queue))
        self.assertEqual(self.parse('show', 'J1.1', '--nodes-config', '/c').nodes_config, Path('/c'))

    def test_bind_queue_keeps_its_own_tokens_and_add_keeps_its_argv(self):
        bound = self.parse('manifest', 'bind-queue', '--project-root', '/p', '--node', 'token',
                           '--queue', 'research', '--state-root', '/s', '--state', '/e')
        self.assertEqual((bound.legacy_node, bound.legacy_queue, bound.node, bound.state),
                         ('token', 'research', None, Path('/e')))
        added = self.parse('add', '--name', 'x', '--engine', 'ORCA', '--cwd', '/w', '--cpus', '1',
                           '--memory-gib', '1', '--state', '/f', '--', '/bin/echo', '--state', 'literal')
        self.assertEqual(added.state, Path('/f'))
        self.assertEqual(added.argv[-3:], ['/bin/echo', '--state', 'literal'])


if __name__ == '__main__':
    unittest.main()
