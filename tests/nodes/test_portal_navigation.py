"""Full portal interactions preserve node/attempt identity and deliberate viewports."""
from tests.ui_readiness import await_laid_out
from collections import deque
from contextlib import asynccontextmanager
from copy import deepcopy
from functools import wraps
import threading
import time
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from cmw.progress.models import ProgressSnapshot
from tests.nodes.test_portal import FakeBackend, NodesApp
from tests import waiting

if NodesApp is not None:
    from cmw.jobs.copy_ui import FrozenText
    from cmw.nodes.portal import row_key
    from cmw.nodes.portal_views import FetchDialog, NodeFiles
    from textual.widgets import DataTable, Static


def many_jobs(owner, *, remote=False):
    backend = FakeBackend(owner, remote=remote)
    template = deepcopy(backend.jobs[0])
    template['resources'].update(mpi_ranks=8, threads_per_rank=1)
    template['reason'] = ''
    backend.jobs = []
    for number in range(1, 37):
        attempt = uuid5(NAMESPACE_URL, owner + '/navigation/' + str(number)).hex
        job = deepcopy(template)
        job.update(id=number, display_id=f'J{number}.1', attempt_id=attempt,
                   name=f'{owner} distinguishable job {number:02d}', order=number,
                   target={'node_id': backend.node_id, 'queue_id': backend.queue_id,
                           'job_id': number, 'attempt_id': attempt})
        backend.jobs.append(job)
    return backend


def table_view(app):
    """Read visible row identities independently of the restoration implementation."""
    table = app.screen_stack[0].query_one('#table', DataTable)
    rows = table.ordered_rows
    top = int(table.scroll_y)
    height = table.scrollable_content_region.height - table.header_height
    return {'selection': app.selected_key, 'cursor': rows[table.cursor_row].key.value,
            'column': table.cursor_column, 'visible': tuple(row.key.value for row in rows[top:top + height]),
            'x': table.scroll_x, 'y': table.scroll_y,
            'targets': (table.scroll_target_x, table.scroll_target_y),
            'relative': table.cursor_row - table.scroll_y,
            'screen': (app.screen_stack[0].scroll_x, app.screen_stack[0].scroll_y)}


@asynccontextmanager
async def restore_trace(app):
    """Record restoration steps against the parent's layout (diagnostic for CI-only failures).

    Observes only; every wrapped call delegates unchanged. The trace is attached
    to geometry failures so a runner-only ordering can be read from its log.
    """
    from textual.screen import Screen
    trace, started = deque(maxlen=80), time.monotonic()

    def parent():
        return app.screen_stack[0] if app.screen_stack else None

    def table_state():
        table = parent().query_one('#table', DataTable)
        return {'parent_size': tuple(parent().size), 'app_size': tuple(app.size),
                'table_height': table.scrollable_content_region.height, 'scroll_y': table.scroll_y,
                'cursor_row': table.cursor_row, 'top_screen': type(app.screen).__name__}

    def record(step, **fields):
        try:
            fields = {**table_state(), **fields}
        except Exception as exc:  # A missing widget mid-teardown is itself evidence.
            fields['unavailable'] = repr(exc)
        trace.append({'t': round(time.monotonic() - started, 4), 'step': step, **fields})

    def saved(restore):
        tables = [item for item in restore.view.tables if item.table.id == 'table']
        if not tables:
            return {}
        item = tables[0]
        return {'saved_height': item.visible_height, 'saved_cursor_visible': item.cursor_visible,
                'saved_y': item.scroll.y, 'rows_changed': tuple(app._table_rows(item.table)) and
                tuple(row[0] for row in app._table_rows(item.table)) != item.rows,
                'valid': app._restore_valid(restore)}

    def wrap(owner, name, describe=None, after=False):
        original = getattr(owner, name)
        @wraps(original)
        def wrapper(self, *args, **kwargs):
            extra = describe(self, *args) if describe else {}
            record(name, **extra)
            result = original(self, *args, **kwargs)
            if after:
                record(name + ':after')
            return result
        return patch.object(owner, name, wrapper)

    def screen_event(name):
        original = getattr(Screen, name)
        @wraps(original)  # Textual passes an event only to handlers whose signature takes one.
        def wrapper(self, *args, **kwargs):
            if self is parent():
                record(name, args=repr(args)[:60])
            return original(self, *args, **kwargs)
        return patch.object(Screen, name, wrapper)

    restore_args = lambda self, restore: saved(restore)
    with wrap(NodesApp, 'restore_view', lambda self, view: {'view_screen': type(view.screen).__name__}), \
            wrap(NodesApp, '_restore_cursor', restore_args), wrap(NodesApp, '_cursor_drained', restore_args), \
            wrap(NodesApp, '_restore_offsets', restore_args, after=True), \
            wrap(NodesApp, '_discard_restore', restore_args), \
            wrap(NodesApp, 'render_state', lambda self: {'pending': self.navigation_pending(parent()),
                                                         'covered': self.navigation_origin_covered(parent()),
                                                         'card_height': self.card_height}, after=True), \
            screen_event('_on_screen_resume'), screen_event('_screen_resized'), screen_event('_refresh_layout'):
        yield trace


@unittest.skipIf(NodesApp is None, 'Jobs UI extra unavailable')
class PortalNavigationTests(unittest.IsolatedAsyncioTestCase):
    maxDiff = None

    def app(self):
        backends = {'MBP': many_jobs('MBP'), 'MINI': many_jobs('MINI', remote=True)}
        return NodesApp(backends), backends

    async def until(self, pilot, predicate, description, diagnostics=None):
        await waiting.until(predicate, pilot=pilot, timeout=10,
                            what='Frontend condition did not become true: ' + description,
                            detail=None if diagnostics is None else lambda: 'state=' + repr(diagnostics()))

    async def no_restore_due(self, app, pilot):
        """Wait until the portal has no view restore running or still owed; scroll right after, without awaiting.

        A reply drawn during a restore leaves its own restore to the next redraw.
        Real scrolling is input and cancels a restore, but a fixture's `scroll_to`
        is not: a restore saved before it would undo it.
        """
        await self.until(pilot, lambda: not app.navigation_pending()
                         and not app.screen_stack[0]._layout_required
                         and app.restored_layout == (app.columns, tuple(app.row_keys), app.card_height, app.viewport),
                         'no view restore running or owed')

    async def position(self, app, backends, pilot, number=25, *, where='middle'):
        await self.until(pilot, lambda: len(app.rows) == 72 and not app.navigation_pending(),
                         'both nodes populated and startup restoration completed')
        predecessor = backends['MINI'].jobs[number - 2]
        predecessor_key = row_key(predecessor['target'])
        target = backends['MINI'].jobs[number - 1]['target']
        app.select(predecessor_key)
        app.render_state()
        def setup_state():
            return {**table_view(app), 'pending_restores': len(app._navigation_restores),
                    'pending_layout': app.screen_stack[0]._layout_required,
                    'predecessor_progress': app.selected_snapshot('MINI', predecessor) is not None}
        # This is fixture positioning, before the real keyboard interaction.
        # A programmatic selection can precede a queued structural restoration.
        await self.until(pilot, lambda: app.selected_key == predecessor_key
                         and table_view(app)['cursor'] == predecessor_key
                         and app.selected_snapshot('MINI', predecessor) is not None
                         and not app.navigation_pending()
                         and not app.screen_stack[0]._layout_required,
                         'synthetic predecessor selection and card layout settled', setup_state)
        await pilot.press('down')
        await self.until(pilot, lambda: app.selected_key == row_key(target)
                         and app.selected_snapshot('MINI', backends['MINI'].jobs[number - 1]) is not None,
                         'keyboard selection and scientific observation', setup_state)
        await self.no_restore_due(app, pilot)
        table = app.query_one('#table', DataTable)
        index = app.row_keys.index(row_key(target))
        height = table.scrollable_content_region.height - table.header_height
        offset = {'top': 0, 'middle': min(4, height - 1), 'bottom': height - 1,
                  'offscreen': height + 15}[where]
        table.scroll_to(x=min(3, table.max_scroll_x), y=index - offset,
                        animate=False, immediate=True)
        await pilot.pause()
        return deepcopy(target)

    async def open_details(self, app, pilot, *, mouse=False):
        table = app.query_one('#table', DataTable)
        if mouse:
            relative = table.header_height + table.cursor_row - int(table.scroll_y)
            self.assertTrue(await pilot.click('#table', offset=(3, relative)))
        else:
            await pilot.press('enter')
        await self.until(pilot, lambda: isinstance(app.screen, FrozenText), 'Details opened')

    async def status_update(self, app, backends, pilot, mutate=lambda backend: None):
        """Release an actual timer-started backend response at an explicit barrier."""
        backend, lane = backends['MINI'], app.lanes['MINI']
        gate = threading.Event()
        backend.blocks['status'] = gate
        received, calls = lane.received, len(backend.calls)
        lane.next_poll = 0
        try:
            await self.until(pilot, lambda: any(call[0] == 'status' for call in backend.calls[calls:]),
                             'gated status request started')
            mutate(backend)
            gate.set()
            await self.until(pilot, lambda: lane.received != received, 'status response accepted')
        finally:
            gate.set()
            backend.blocks.pop('status', None)
        await pilot.pause()

    async def returned(self, app, pilot):
        await self.until(pilot, lambda: len(app.screen_stack) == 1, 'returned to portal')
        await self.until(pilot, lambda: not app.navigation_pending(), 'restoration completed')
        await pilot.pause()

    def assert_same_view(self, before, app):
        self.assertEqual(table_view(app), before)

    async def test_cursor_survives_refresh_before_highlight_delivery(self):
        app, backends = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.until(pilot, lambda: len(app.rows) == 72 and not app.navigation_pending(),
                             'initial node rows and layout')
            predecessor = backends['MINI'].jobs[23]
            selected = backends['MINI'].jobs[24]
            old_key, new_key = row_key(predecessor['target']), row_key(selected['target'])
            app.select(old_key)
            app.render_state()
            await self.until(pilot, lambda: table_view(app)['cursor'] == old_key
                             and app.selected_snapshot('MINI', predecessor) is not None
                             and not app.navigation_pending()
                             and not app.screen_stack[0]._layout_required,
                             'predecessor selection and layout')
            table = app.query_one('#table', DataTable)
            generation = app.selection_generation
            table.action_cursor_down()
            self.assertEqual(table.ordered_rows[table.cursor_row].key.value, new_key)
            self.assertEqual(app.selected_key, old_key)

            app.render_state()

            self.assertEqual(app.selected_key, new_key)
            self.assertEqual(table.ordered_rows[table.cursor_row].key.value, new_key)
            await pilot.pause()
            self.assertEqual(app.selected_key, new_key)
            self.assertEqual(app.selection_generation, generation + 1)

    async def test_new_cursor_movement_invalidates_pending_portal_restoration(self):
        app, backends = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.position(app, backends, pilot, 24)
            table = app.query_one('#table', DataTable)
            before = app.selected_key
            target = row_key(backends['MINI'].jobs[24]['target'])
            callbacks = []
            original_schedule = app.call_after_refresh

            def schedule(callback, *args, **kwargs):
                if callback == app._restore_cursor:
                    callbacks.append(args[0])
                    return True
                return original_schedule(callback, *args, **kwargs)

            with patch.object(app, 'call_after_refresh', side_effect=schedule):
                app.restore_view(app.capture_view())
                self.assertTrue(app.navigation_pending())
                table.action_cursor_down()
                self.assertEqual(app.selected_key, before)
                self.assertFalse(app.navigation_pending())
                app.render_state()
                self.assertEqual(app.selected_key, target)
                for token in callbacks:
                    app._restore_cursor(token)
                    app._restore_offsets(token)
                self.assertEqual(table.ordered_rows[table.cursor_row].key.value, target)
                self.assertEqual(app.selected_key, target)
            await pilot.pause()
            self.assertEqual(app.selected_key, target)

    async def test_files_cursor_movement_invalidates_pending_parent_return(self):
        app, backends = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.position(app, backends, pilot, 24)
            target = app.selected()[1]['target']
            result = {'locations': [
                {'location_id': role, 'role': role, 'accessibility': 'AVAILABLE',
                 'kind': 'directory', 'node_path': '/unopened/' + role}
                for role in ('input', 'output')]}
            files = NodeFiles('MINI', target, 'Synthetic locations', result)
            app.push_screen(files)
            await self.until(pilot, lambda: files.is_mounted, 'synthetic Files mounted')
            await await_laid_out(files.query_one(DataTable))
            table = files.query_one(DataTable)
            callbacks = []
            with patch.object(app, 'call_after_refresh', side_effect=lambda callback, token: callbacks.append(token)):
                app.restore_view(app.capture_view(files))
                self.assertTrue(app.navigation_pending(files))
                table.action_cursor_down()
                self.assertFalse(app.navigation_pending(files))
                for token in callbacks:
                    app._restore_cursor(token)
                    app._restore_offsets(token)
                self.assertEqual(table.cursor_row, 1)
            await pilot.pause()
            self.assertEqual(table.cursor_row, 1)

    async def test_mouse_keyboard_j25_j24_repeat_at_required_geometries(self):
        for size in ((77, 24), (80, 24), (100, 30), (140, 40)):
            with self.subTest(size=size):
                app, backends = self.app()
                async with app.run_test(size=size) as pilot:
                    for number, mouse in ((25, False), (24, True)):
                        target = await self.position(app, backends, pilot, number, where='bottom')
                        before = table_view(app)
                        for _ in range(2):
                            await self.open_details(app, pilot, mouse=mouse)
                            self.assertIn('MINI / research / ' + f'J{number}.1', app.screen.text)
                            await self.status_update(app, backends, pilot)
                            await pilot.press('escape')
                            await self.returned(app, pilot)
                            self.assert_same_view(before, app)
                            await self.status_update(app, backends, pilot)
                            self.assert_same_view(before, app)
                            self.assertEqual(app.selected()[1]['target'], target)

    async def test_append_reorder_preserve_anchor_middle_and_offscreen(self):
        for where in ('top', 'middle', 'offscreen'):
            with self.subTest(position=where):
                app, backends = self.app()
                async with app.run_test(size=(100, 30)) as pilot:
                    target = await self.position(app, backends, pilot, where=where)
                    before = table_view(app)
                    await self.open_details(app, pilot)
                    def append(backend):
                        new = deepcopy(backend.jobs[-1])
                        new.update(id=37, display_id='J37.1', attempt_id='new-37')
                        new['target'].update(job_id=37, attempt_id='new-37')
                        backend.jobs.append(new)
                    await self.status_update(app, backends, pilot, append)
                    await pilot.press('escape')
                    await self.returned(app, pilot)
                    self.assert_same_view(before, app)
                    await self.open_details(app, pilot)
                    await self.status_update(app, backends, pilot,
                                             lambda backend: setattr(backend, 'jobs', backend.jobs[4:] + backend.jobs[:4]))
                    await pilot.press('escape')
                    await self.returned(app, pilot)
                    after = table_view(app)
                    self.assertEqual(after['selection'], before['selection'])
                    self.assertEqual(after['cursor'], before['cursor'])
                    self.assertEqual(after['visible'][0], before['visible'][0])
                    self.assertEqual(after['x'], before['x'])
                    if where != 'offscreen':
                        self.assertEqual(after['visible'], before['visible'])
                        self.assertEqual(after['relative'], before['relative'])
                    self.assertEqual(app.selected()[1]['target'], target)
                    await self.status_update(app, backends, pilot)
                    self.assertEqual(table_view(app), after)

    async def test_height_and_resize_preserve_offscreen_anchor(self):
        app, backends = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.position(app, backends, pilot, where='offscreen')
            before = table_view(app)
            await self.open_details(app, pilot)
            backend = backends['MINI']
            backend.snapshot = ProgressSnapshot(backend.context, 'height-fixture', status='UNAVAILABLE',
                                                phase='No parsed progress', read_health='UNAVAILABLE')
            app.lanes['MINI'].next_progress = 0
            await self.until(pilot, lambda: app.selected_snapshot('MINI', backend.jobs[24]).adapter == 'height-fixture',
                             'scientific card height update')
            await pilot.resize_terminal(80, 24)
            await pilot.press('escape')
            await self.returned(app, pilot)
            after = table_view(app)
            for key in ('selection', 'cursor', 'x', 'y', 'screen'):
                self.assertEqual(after[key], before[key])
            self.assertEqual(after['visible'][0], before['visible'][0])
            await self.status_update(app, backends, pilot)
            self.assertEqual(table_view(app), after)

    async def test_resize_sequence_settles_geometry_with_delayed_modal_updates(self):
        from tests.campaign.geometry import GeometryProbe, RESIZE_SEQUENCE, geometry_problems
        from tests.progress.test_scientific_card import example

        for where in ('top', 'offscreen'):
            with self.subTest(position=where):
                app, backends = self.app()
                backend = backends['MINI']
                backend.snapshot = example()
                probe = GeometryProbe()
                async with app.run_test(size=RESIZE_SEQUENCE[0]) as pilot, restore_trace(app) as trace:
                    await self.until(pilot, lambda: len(app.rows) == 72 and not app.navigation_pending(),
                                     'initial node layout')
                    target = deepcopy(backend.jobs[24]['target'])
                    app.select(row_key(target))
                    await self.until(pilot, lambda: app.selected_key == row_key(target)
                                     and app.selected_snapshot(*app.selected()) is not None
                                     and not app.navigation_pending(), 'selected fixture observation')
                    await self.no_restore_due(app, pilot)
                    table = app.query_one('#table', DataTable)
                    offset = 0 if where == 'top' else table.scrollable_content_region.height + 15
                    table.scroll_to(y=table.cursor_row - offset, animate=False, immediate=True)
                    await pilot.pause()
                    states = []
                    for index, size in enumerate(RESIZE_SEQUENCE):
                        trace.clear()
                        before = table_view(app)
                        await self.open_details(app, pilot)
                        backend.snapshot = ProgressSnapshot(backend.context, 'height-fixture',
                            status='UNAVAILABLE', phase='No parsed progress', read_health='UNAVAILABLE')
                        app.lanes['MINI'].next_progress = 0
                        await self.until(pilot, lambda: app.selected_snapshot(*app.selected()).adapter == 'height-fixture',
                                         'delayed smaller scientific card')
                        def mutate(node):
                            if index == 1:
                                new = deepcopy(node.jobs[-1])
                                new.update(id=37, display_id='J37.1', attempt_id='resize-new-37')
                                new['target'].update(job_id=37, attempt_id='resize-new-37')
                                node.jobs.append(new)
                            if index == 2:
                                node.jobs = node.jobs[4:] + node.jobs[:4]
                        await self.status_update(app, backends, pilot, mutate)
                        await pilot.resize_terminal(*size)
                        backend.snapshot = example()
                        app.lanes['MINI'].next_progress = 0
                        await self.until(pilot, lambda: app.selected_snapshot(*app.selected()).adapter == 'test',
                                         'delayed full scientific card')
                        await pilot.press('escape')
                        try:
                            state = await probe.settled(app, size, require_visible=where == 'top')
                        except AssertionError as exc:
                            raise AssertionError({'step': index, 'size': size, 'failure': exc.args[0],
                                                  'restore_trace': list(trace)}) from exc
                        states.append(state)
                        self.assertEqual(state['selected'], row_key(target))
                        if where == 'offscreen' or before['relative'] < len(state['visible']):
                            self.assertEqual(table_view(app)['visible'][0], before['visible'][0])
                        if where == 'offscreen':
                            self.assertFalse(state['selected_visible'])
                        painted = '\n'.join(state['painted_card'])
                        for literal in ('rms', '1.89', '|d eps|', '2.9332', 'EDIFF', '1E-5', 'matched', 'data'):
                            self.assertIn(literal, painted)
                        # The capture oracle rejects the original 100→77 stale-card shape.
                        stale = {**state, 'frame_widths': [93] * 8, 'card_widths': [93] * 8}
                        self.assertIn('card frame retains a different width', geometry_problems(stale, (77, 24)))
                        pending = {**state, 'pending_restores': 1}
                        self.assertIn('layout or navigation restoration is pending', geometry_problems(pending, size))
                    self.assertGreater(states[-1]['card_layout_generation'], states[0]['card_layout_generation'])
                    await self.status_update(app, backends, pilot)
                    later = await probe.settled(app, RESIZE_SEQUENCE[-1], require_visible=where == 'top')
                    self.assertEqual(later['selected'], states[-1]['selected'])
                    self.assertEqual(later['scroll'], states[-1]['scroll'])
                    self.assertFalse(any(call[0].startswith('control.') for call in backend.calls))

    async def test_card_growth_under_a_modal_is_restored_after_the_return(self):
        """The card can grow under a modal and reach layout only after the return restore."""
        from tests.progress.test_scientific_card import example

        app, backends = self.app()
        backend = backends['MINI']
        small = ProgressSnapshot(backend.context, 'height-fixture', status='UNAVAILABLE',
                                 phase='No parsed progress', read_health='UNAVAILABLE')
        backend.snapshot = small
        async with app.run_test(size=(77, 24)) as pilot:
            await self.until(pilot, lambda: len(app.rows) == 72 and not app.navigation_pending(),
                             'initial node layout')
            target = deepcopy(backend.jobs[24]['target'])
            app.select(row_key(target))
            await self.until(pilot, lambda: app.selected_key == row_key(target)
                             and app.selected_snapshot(*app.selected()) is not None
                             and app.card_height == 3 and not app.navigation_pending(), 'small scientific card')
            table = app.query_one('#table', DataTable)
            table.scroll_to(y=table.cursor_row, animate=False, immediate=True)
            await pilot.pause()
            await self.until(pilot, lambda: app.restored_layout is not None and not app.navigation_pending(),
                             'uncovered layout recorded')
            await self.open_details(app, pilot)
            backend.snapshot = example()
            app.lanes['MINI'].next_progress = 0
            await self.until(pilot, lambda: app.selected_snapshot(*app.selected()).adapter == 'test'
                             and app.card_height > 3, 'card grew while covered')
            rendering, restores = [], []
            render_state, restore_view = app.render_state, app.restore_view

            def traced_render():
                rendering.append(True)
                try:
                    render_state()
                finally:
                    rendering.pop()

            def traced_restore(view):
                restores.append('render' if rendering else 'return')
                return restore_view(view)
            with patch.object(app, 'render_state', traced_render), patch.object(app, 'restore_view', traced_restore):
                await pilot.press('escape')
                await self.returned(app, pilot)
                # The covered growth must be restored by an uncovered render, even if that
                # render itself changes nothing: the return restore may predate its layout.
                await self.until(pilot, lambda: 'render' in restores and not app.navigation_pending(),
                                 'uncovered render restored the covered layout change', lambda: restores)
            await pilot.pause()
            self.assertEqual(restores[0], 'return')
            self.assertIn(row_key(target), table_view(app)['visible'])

    async def test_removed_or_replaced_attempt_never_transfers_selection(self):
        for number, replaced in ((15, False), (15, True), (25, False), (25, True)):
            with self.subTest(number=number, replaced=replaced):
                app, backends = self.app()
                async with app.run_test(size=(100, 30)) as pilot:
                    target = await self.position(app, backends, pilot, number=number)
                    before = table_view(app)
                    await self.open_details(app, pilot)
                    def remove_or_replace(backend):
                        if replaced:
                            backend.jobs[number - 1]['attempt_id'] = 'replacement-attempt'
                            backend.jobs[number - 1]['target']['attempt_id'] = 'replacement-attempt'
                        else:
                            del backend.jobs[number - 1]
                    await self.status_update(app, backends, pilot, remove_or_replace)
                    await pilot.press('escape')
                    await self.returned(app, pilot)
                    self.assertEqual(app.selected_key, row_key(target))
                    self.assertIsNone(app.selected())
                    self.assertTrue(app.query_one('#table', DataTable).has_class('navigation-unavailable'))
                    self.assertIn('no longer', str(app.query_one('#selected', Static).render()))
                    table = app.query_one('#table', DataTable)
                    self.assertEqual(table.scroll_y, min(before['y'], table.max_scroll_y))
                    if before['y'] <= table.max_scroll_y:
                        self.assertEqual(table_view(app)['visible'][0], before['visible'][0])
                    for backend in backends.values():
                        self.assertFalse(any(call[0].startswith('control.') for call in backend.calls))
                    # The fallback has no authority until a new, deliberate row action.
                    mouse = (number == 15) != replaced
                    if mouse:
                        index = int(table.scroll_y) + 1
                        expected_key = table.ordered_rows[index].key.value
                        expected_target = deepcopy(app.rows[expected_key][1]['target'])
                        self.assertTrue(await pilot.click('#table', offset=(3, table.header_height + 1)))
                    else:
                        index = min(table.cursor_row + 1, table.row_count - 1)
                        expected_key = table.ordered_rows[index].key.value
                        expected_target = deepcopy(app.rows[expected_key][1]['target'])
                        await pilot.press('down')
                        self.assertEqual(app.selected_key, expected_key)
                        await pilot.press('enter')
                    await self.until(pilot, lambda: isinstance(app.screen, FrozenText) and app.screen.is_mounted,
                                     'explicit fallback-row inspection')
                    self.assertEqual(app.selected()[1]['target'], expected_target)
                    self.assertNotEqual(app.selected_key, row_key(target))
                    self.assertFalse(table.has_class('navigation-unavailable'))
                    self.assertIn(app.selected()[1]['display_id'], app.screen.text)
                    await pilot.press('escape')
                    await self.returned(app, pilot)
                    self.assertEqual(app.selected()[1]['target'], expected_target)
                    for backend in backends.values():
                        self.assertFalse(any(call[0].startswith('control.') for call in backend.calls))

    async def test_unreachable_return_and_reconnect_keep_new_deliberate_node(self):
        app, backends = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.position(app, backends, pilot)
            before = table_view(app)
            await self.open_details(app, pilot)
            backends['MINI'].fail = True
            app.lanes['MINI'].next_poll = 0
            await self.until(pilot, lambda: app.lanes['MINI'].error is not None, 'node unavailable')
            await pilot.press('escape')
            await self.returned(app, pilot)
            self.assert_same_view(before, app)
            self.assertIn('connection lost (1/3)', str(app.query_one('#selected', Static).render()))
            await pilot.press('ctrl+home')
            await self.until(pilot, lambda: app.selected()[0] == 'MBP', 'new deliberate local-node selection')
            selected = deepcopy(app.selected()[1]['target'])
            backends['MINI'].fail = False
            app.lanes['MINI'].next_poll = 0
            await self.until(pilot, lambda: app.lanes['MINI'].error is None, 'remote node reconnected')
            self.assertEqual(app.selected()[1]['target'], selected)
            self.assertEqual(app.selected()[0], 'MBP')

    async def test_nested_files_dialog_restores_only_actual_parent(self):
        app, backends = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            target = await self.position(app, backends, pilot)
            before = table_view(app)
            await pilot.press('f')
            await self.until(pilot, lambda: isinstance(app.screen, NodeFiles) and app.screen.is_mounted, 'remote Files')
            parent = app.screen
            with patch.object(app, 'restore_view', wraps=app.restore_view) as restore:
                await await_laid_out(parent.query_one('#node-files-fetch'), hit_test=True)
                await pilot.click('#node-files-fetch')
                await self.until(pilot, lambda: isinstance(app.screen, FetchDialog) and app.screen.is_mounted, 'nested fetch form')
                self.assertEqual(app.screen.target, target)
                await await_laid_out(app.screen.query_one('#fetch-back'), hit_test=True)
                await pilot.click('#fetch-back')
                await self.until(pilot, lambda: app.screen is parent and not app.navigation_pending(), 'intermediate Files return')
                self.assertEqual([call.args[0].screen for call in restore.call_args_list], [parent])
                await await_laid_out(parent.query_one('#node-files-back'), hit_test=True)
                await pilot.click('#node-files-back')
                await self.returned(app, pilot)
            self.assert_same_view(before, app)
            for backend in backends.values():
                self.assertFalse(any(call[0].startswith('fetch') for call in backend.calls))

    async def test_files_readiness_waits_for_first_layout(self):
        import asyncio
        from textual.screen import Screen
        app, backends = self.app()
        original = Screen._refresh_layout
        held = []
        release = False
        def layout(screen, *args, **kwargs):
            if isinstance(screen, NodeFiles) and not release:
                held.append((screen, args, kwargs))
                return
            return original(screen, *args, **kwargs)
        async with app.run_test(size=(100, 30)) as pilot:
            await self.position(app, backends, pilot)
            with patch.object(Screen, '_refresh_layout', layout):
                await pilot.press('f')
                await self.until(pilot, lambda: isinstance(app.screen, NodeFiles)
                                 and app.screen.is_mounted, 'Files mounted before layout')
                button = app.screen.query_one('#node-files-fetch')
                self.assertFalse(button.region)
                pending = asyncio.create_task(await_laid_out(button, hit_test=True))
                started = asyncio.Event()
                asyncio.get_running_loop().call_soon(started.set)
                await asyncio.wait_for(started.wait(), 1)
                self.assertFalse(pending.done())
                release = True
                for screen, args, kwargs in held:
                    screen.call_later(layout, screen, *args, **kwargs)
                app.screen.refresh(layout=True)
                await pending
                self.assertTrue(button.region)
                self.assertIs(app.get_widget_at(*button.region.offset)[0], button)
                await pilot.click('#node-files-fetch')
                await self.until(pilot, lambda: isinstance(app.screen, FetchDialog), 'Fetch opened')

    async def test_genuine_input_before_deferred_restore_wins(self):
        from tests.campaign.navigation_trace import NavigationTrace
        for order in ('restore-first', 'progress-first'):
            with self.subTest(schedule=order):
                app, backends = self.app()
                async with app.run_test(size=(100, 30)) as pilot:
                    await self.position(app, backends, pilot)
                    with NavigationTrace(app, 'genuine-input-'+order) as trace:
                        await self.open_details(app, pilot)
                        queued = []
                        original = app._restore_cursor
                        gate = threading.Event()
                        backend = backends['MINI']
                        backend.blocks['progress'] = gate
                        try:
                            # Gate only return restoration and the scientific response.
                            # Normal polling, layout watchers and genuine input stay active.
                            with patch.object(app, '_restore_cursor', side_effect=queued.append):
                                await pilot.press('escape')
                                await self.until(pilot, lambda: bool(queued), 'return callback queued')
                            trace.mark('return:callback-gated')
                            await pilot.press('down')
                            await self.until(pilot, lambda: any(call[0] == 'progress' and call[2]['job_id'] == 26
                                             for call in backend.calls), 'new target progress request gated')
                            new_view = table_view(app)
                            pending_geometry = trace.snapshot()
                            trace.mark('new-input:pending-science')
                            target = deepcopy(backend.jobs[25]['target'])
                            self.assertEqual(app.selected()[1]['target'], target)
                            if order == 'restore-first':
                                for pending in queued:
                                    original(pending)
                                await self.returned(app, pilot)
                                trace.mark('stale-callbacks:released')
                                self.assertEqual(trace.snapshot()['card_region'], pending_geometry['card_region'])
                                self.assertEqual(trace.snapshot()['tables'][0]['region'], pending_geometry['tables'][0]['region'])
                                self.assert_same_view(new_view, app)
                            gate.set()
                            await self.until(pilot, lambda: app.selected_snapshot('MINI', backend.jobs[25]) is not None
                                             and not app.navigation_pending()
                                             and not app.screen_stack[0]._layout_required,
                                             'late scientific response and changed card layout settled')
                            await pilot.pause()
                            trace.mark('late-science:settled')
                            settled = table_view(app)
                            geometry = trace.snapshot()
                            self.assertGreater(geometry['card_region'][3], pending_geometry['card_region'][3])
                            self.assertLess(geometry['tables'][0]['region'][3], pending_geometry['tables'][0]['region'][3])
                            # In this fixture the cursor still fits after the card grows.
                            # Preserve every intent field; only the visible row count changes.
                            for key in ('selection', 'cursor', 'column', 'x', 'y', 'targets', 'relative', 'screen'):
                                self.assertEqual(settled[key], new_view[key], key)
                            self.assertGreater(len(settled['visible']), settled['relative'])
                            self.assertEqual(settled['visible'], new_view['visible'][:len(settled['visible'])])
                            self.assertEqual(app.selected()[1]['target'], target)
                            if order == 'progress-first':
                                for pending in queued:
                                    original(pending)
                                await self.returned(app, pilot)
                                trace.mark('stale-callbacks:released')
                                self.assert_same_view(settled, app)
                            await self.status_update(app, backends, pilot)
                            trace.mark('later-normal-refresh:settled')
                            self.assert_same_view(settled, app)
                        finally:
                            gate.set()
                            backend.blocks.pop('progress', None)
