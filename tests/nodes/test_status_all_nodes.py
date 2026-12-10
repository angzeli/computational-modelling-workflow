"""`cmw jobs status --all-nodes`: one status per enrolled default queue; failures stay reported."""
from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

from cmw.cli import main
from cmw.nodes import connections
from cmw.nodes.protocol import NodeError


def entry(node_id):
    return {'node_id': node_id, 'default_queue': 'default', 'queues': {'default': node_id[::-1]}}


class FakeBackend:
    closed = []

    def __init__(self, alias, entry, queue=None):
        if alias == 'offline':
            raise NodeError('TRANSPORT_FAILED', 'connection refused')
        self.alias, self.queue, self.node_id = alias, entry['default_queue'], entry['node_id']
        self.queue_id = entry['queues'][self.queue]

    def call(self, operation, *args, **kwargs):
        assert operation == 'status'
        if self.alias == 'refusing':
            error = NodeError('AUTH_REQUIRED', 'sign in first')
            error.command = 'cmw nodes auth refusing'
            raise error
        return {'observed_at': 1.0, 'host': {}, 'result': {'state': {'jobs': [], 'queue': self.alias}}}

    def close(self):
        FakeBackend.closed.append(self.alias)


class StatusAllNodesTests(unittest.TestCase):
    def invoke(self, aliases, *args):
        FakeBackend.closed = []
        output = io.StringIO()
        entries = {alias: entry(f'{alias:0<32}'[:32]) for alias in aliases}
        with redirect_stdout(output), \
             patch.object(connections, 'read_connections', return_value=entries), \
             patch.object(connections, 'ConnectedBackend', FakeBackend), \
             patch('cmw.jobs.cli.status_text', lambda state: f"STATE {state['queue']}"):
            code = main(['jobs', 'status', '--all-nodes', *args])
        return code, output.getvalue()

    def test_every_node_answers(self):
        code, text = self.invoke(['alpha', 'beta'], '--json')
        payload = json.loads(text)
        self.assertEqual((code, payload['schema'], payload['partial']), (0, 1, False))
        self.assertEqual([node['alias'] for node in payload['nodes']], ['alpha', 'beta'])
        self.assertEqual(payload['nodes'][0]['envelope']['result']['state']['queue'], 'alpha')
        self.assertEqual(sorted(FakeBackend.closed), ['alpha', 'beta'])

    def test_unanswered_nodes_are_reported_not_dropped(self):
        code, text = self.invoke(['alpha', 'offline', 'refusing'], '--json')
        payload = json.loads(text)
        self.assertEqual((code, payload['partial']), (2, True))
        errors = {node['alias']: node['error'] for node in payload['nodes']}
        self.assertIsNone(errors['alpha'])
        self.assertEqual(errors['offline'], {'code': 'TRANSPORT_FAILED', 'message': 'connection refused'})
        self.assertEqual(errors['refusing']['command'], 'cmw nodes auth refusing')
        code, text = self.invoke(['alpha', 'offline'])
        self.assertEqual(code, 2)
        self.assertIn('STATE alpha', text)
        self.assertIn('UNAVAILABLE TRANSPORT_FAILED: connection refused', text)

    def test_selection_conflicts_and_empty_registry_refuse(self):
        code, text = self.invoke(['alpha'], '--node', 'alpha')
        self.assertEqual((code, json.loads(text)['code']), (2, 'INVALID_SELECTION'))
        code, text = self.invoke([])
        self.assertEqual((code, json.loads(text)['code']), (2, 'UNKNOWN_NODE'))


if __name__ == '__main__':
    unittest.main()
