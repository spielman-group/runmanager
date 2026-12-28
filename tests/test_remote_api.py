#####################################################################
#                                                                   #
# /tests/test_remote_api.py                                         #
#                                                                   #
# Copyright 2026, JQI                                               #
# Author: Ian Spielman                                              #
#                                                                   #
# This file is part of runmanager, in the labscript suite           #
# (see http://labscriptsuite.org), and is licensed under the        #
# Simplified BSD License. See the license.txt file in the root of   #
# the project for the full license.                                 #
#                                                                   #
#####################################################################
"""What runmanager's server answers a remote caller.

These are the commands a plugin or an optimizer sends. BLACS's side of the
handover, queue_exchange, is tested in blacs.

Each is sent by the real RunmanagerClient to a real RunmanagerServer on a free
port, so a command reaches its handler under the name the client sends it by,
and an exception the handler returns is raised by the client, as for any caller.
The exceptions are the tests that drive Engage on the application, as the
operator's Engage button does.
"""
import datetime
import os
import queue
import shutil
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import labscript_utils.h5_lock, h5py
from labscript_utils.labconfig import load_appconfig, save_appconfig
from labscript_utils.qtwidgets.fingertab import FingerTabWidget
import numpy as np
from qtutils import inmain
from qtutils.qt.QtCore import QCoreApplication, QEvent, Qt
from qtutils.qt.QtGui import QStandardItemModel
from qtutils.qt.QtWidgets import QApplication, QComboBox, QToolButton
import runmanager
import runmanager.globals_file as globals_file
from runmanager.client import (
    COMPILE_COMPILED,
    COMPILE_WAITING,
    SUBMISSION_MODE_LAST_SEQUENCE,
    SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE,
    RunmanagerClient,
    SequenceRefused,
)
# fixtures stubs the splash and does the guarded import of the
# application, once, for every test module. Importing
# runmanager.__main__ here instead would show the startup banner.
from fixtures import (
    DATASET_NAMING,
    GroupTab,
    RunManager,
    RunmanagerServer,
    free_port,
    labconfig,
    load_main_ui,
    main_module,
    wait_for,
)
from runmanager.queueing import (
    COMPILE_MODE_EAGER,
    COMPILE_MODE_LAZY,
    QueueController,
    QueueManager,
)


class FakeApp:
    """The application over a real QueueManager, which is all these commands read."""

    def __init__(self):
        self.queue_controller = QueueController()
        self.queue_manager = QueueManager(
            self.queue_controller,
            lambda item, default_globals: None,
            lambda labscript_file, path: (True, ''),
            lambda path: None,
            lambda *args, **kwargs: None,
        )


class RemoteCommandTestCase(unittest.TestCase):
    """A server with an application behind it, for the length of one test."""

    def make_app(self):
        """The application the server under test reaches through."""
        return FakeApp()

    def setUp(self):
        global _qapplication
        if QApplication.instance() is None:
            # Held for the life of the process: a QApplication that is garbage
            # collected takes every widget built under it down with it.
            _qapplication = QApplication([])
        self.app = self.make_app()
        self.addCleanup(self.app.queue_manager.shutdown)
        # The group tabs reach the application through this module global, which
        # the application assigns to itself on startup. Nothing starts here, so
        # the test puts it there and takes it away again.
        patcher = mock.patch.object(main_module, 'app', self.app)
        patcher.start()
        self.addCleanup(patcher.stop)
        # On a free port, on loopback, never runmanager's own:
        server = RunmanagerServer(
            self.app, port=free_port(), bind_address='tcp://127.0.0.1'
        )
        self.addCleanup(server.shutdown)
        self.client = RunmanagerClient(host='127.0.0.1', port=server.port, timeout=10)

    def request(self, method, *args, **kwargs):
        # Most handlers hop to the main thread, as the running server's do, so
        # the client asks from another thread while this one processes events:
        answer = {}

        def ask():
            try:
                answer['value'] = method(*args, **kwargs)
            except Exception as exc:
                answer['error'] = exc

        asker = threading.Thread(target=ask, daemon=True)
        asker.start()
        while asker.is_alive():
            QApplication.processEvents()
            asker.join(0.005)
        if 'error' in answer:
            raise answer['error']
        return answer['value']


_qapplication = None


class SubmittingApp:
    """The application over the whole path a submission takes.

    Globals files, shot naming and numbering, the sequence a batch joins and the
    queue are runmanager's own. The window is stood in for: the group tabs, and
    the preparse thread and what it writes. The compile callback blocks until
    the test releases it, which is where a shot waits while it compiles.
    """

    AXES_COL_NAME = RunManager.AXES_COL_NAME
    AXES_COL_LENGTH = RunManager.AXES_COL_LENGTH
    AXES_COL_SHUFFLE = RunManager.AXES_COL_SHUFFLE
    AXES_ROLE_NAME = RunManager.AXES_ROLE_NAME

    ensure_editable_globals_file = RunManager.ensure_editable_globals_file
    get_queue_append_filepath = RunManager.get_queue_append_filepath
    get_submission_anchor = RunManager.get_submission_anchor
    can_use_alternate_submission_mode = RunManager.can_use_alternate_submission_mode
    update_engage_submission_menu_actions = RunManager.update_engage_submission_menu_actions
    compile_and_queue_shots = RunManager.compile_and_queue_shots
    reindex_run_file_infos = RunManager.reindex_run_file_infos
    name_run_files = RunManager.name_run_files
    prepare_queue_shot = RunManager.prepare_queue_shot
    default_shot_records = RunManager.default_shot_records
    on_abort_clicked = RunManager.on_abort_clicked
    on_engage_clicked = RunManager.on_engage_clicked
    engage = RunManager.engage
    expand_pending_shots = RunManager.expand_pending_shots
    test_compile = RunManager.test_compile
    parse_globals = RunManager.parse_globals
    add_item_to_axes_model = RunManager.add_item_to_axes_model
    update_axes_indentation = RunManager.update_axes_indentation
    update_axes_tab = RunManager.update_axes_tab
    resolve_shot_naming = RunManager.resolve_shot_naming
    preview_shot_naming = RunManager.preview_shot_naming
    shot_naming_profile = 'Standard'
    shot_naming_batch_index = 0
    shot_naming_profiles = {'Standard': False}
    non_default_folder = True

    def __init__(self, directory):
        self.directory = directory
        self.globals_file = os.path.join(directory, 'globals.toml')
        globals_file.new_globals_file(self.globals_file)
        runmanager.new_group(self.globals_file, 'group')
        self.labscript_file = os.path.join(directory, 'experiment.py')
        self.exp_config = labconfig(directory)
        self.previous_default_output_folder = ''
        self.currently_open_groups = {}
        self.n_shots = None
        self.compiling = threading.Event()
        # Compiles are stood in for here, so there is no compiler to interrupt:
        self.child_ready = threading.Event()
        # What a compile answers: whether it worked and, if not, why.
        self.compile_result = (True, '')
        self.scratch_dir = tempfile.TemporaryDirectory(prefix='runmanager_scratch_')
        self.axes_model = QStandardItemModel()
        self.queue_compile_mode_combo = types.SimpleNamespace(
            currentData=lambda: COMPILE_MODE_EAGER
        )
        # What Engage puts in front of the operator instead of raising.
        self.said = []
        self.output_box = types.SimpleNamespace(
            output=lambda text, red=False: self.said.append(text)
        )
        self.ui = types.SimpleNamespace(
            checkBox_run_shots=types.SimpleNamespace(isChecked=lambda: True),
            checkBox_view_shots=types.SimpleNamespace(isChecked=lambda: False),
            lineEdit_labscript_file=types.SimpleNamespace(
                text=lambda: self.labscript_file
            ),
            lineEdit_shot_output_folder=types.SimpleNamespace(
                text=lambda: self.directory
            ),
            pushButton_shuffle=types.SimpleNamespace(
                checkState=lambda: Qt.CheckState.Unchecked
            ),
        )
        # The records of each batch that reached the queue.
        self.batches = []
        # The files compiled, and the files sent to runviewer:
        self.compiled = []
        self.sent_to_runviewer = []
        self.sequences = {}
        self._default_shot_lock = threading.RLock()
        self.queue_controller = QueueController()
        self.queue_manager = QueueManager(
            self.queue_controller,
            self.prepare_queue_shot,
            self.compile_run_file,
            self.sent_to_runviewer.append,
            lambda *args, **kwargs: None,
        )
        submit_batch = self.queue_manager.compile_shots

        def compile_shots(records, send_to_blacs, send_to_runviewer, *, prepend=False):
            self.batches.append(records)
            return submit_batch(records, send_to_blacs, send_to_runviewer, prepend=prepend)

        self.queue_manager.compile_shots = compile_shots

    def compile_run_file(self, labscript_file, path):
        self.compiling.wait()
        self.compiled.append(path)
        return self.compile_result

    def get_active_groups(self, interactive=True):
        return {'group': self.globals_file}

    def check_output_folder_update(self):
        pass

    def set_output_tab_error(self, message):
        pass

    def globals_changed(self):
        # Only the preparse updates the axes, so one the globals no longer
        # produce stays until it runs, and expanding along it is what breaks.
        self.add_item_to_axes_model('outer no_longer_produced', False)

    def wait_until_preparse_complete(self):
        """Do what the preparse does to what a submission reads afterwards."""
        _, shots, _, _, expansions, _ = self.parse_globals(
            self.get_active_groups(), raise_exceptions=False
        )
        self.n_shots = len(shots)
        self.update_axes_tab(expansions, {})


class SubmitShotsTests(RemoteCommandTestCase):
    """Submitting shots by naming the globals that differ between them.

    One entry is one shot, and the batch is made and submitted at once, so its
    shots claim distinct filenames and run numbers. The window is left holding
    the last entry. Nothing is queued until every entry has been evaluated, so
    a refused call leaves the queue as it found it.
    """

    #: The shot already in the queue that every submission here is added to.
    SEQUENCE = {
        'script_basename': 'experiment',
        'sequence_date': '2026-09-18',
        'sequence_index': 7,
        'sequence_id': '20260918T101112_experiment',
    }

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        # Cleanups run in reverse, so this releases the blocked compile before
        # the queue is asked to shut down.
        self.addCleanup(self.app.compiling.set)
        self.define(x='0 # metres', y='2*3', depth='4')
        self.anchor = os.path.join(self.directory, 'experiment_007.h5')
        self.app.queue_manager.enqueue(
            [
                {
                    'path': self.anchor,
                    'shot_id': 'already-queued',
                    'compiled': True,
                    'run_no': 7,
                    'n_runs': 8,
                    'sequence_attrs': dict(self.SEQUENCE),
                }
            ]
        )

    def define(self, **expressions):
        """Give the operator's globals these expressions."""
        for name, expression in expressions.items():
            runmanager.new_global(self.app.globals_file, 'group', name)
            globals_file.set_field(
                self.app.globals_file, 'group', name, 'default', expression
            )

    def scan(self, name, expression):
        """Turn on a scan of this global, as an operator would have left it."""
        globals_file.set_field(self.app.globals_file, 'group', name, 'scan', expression)
        globals_file.set_field(self.app.globals_file, 'group', name, 'scan_enabled', True)
        globals_file.set_field(self.app.globals_file, 'group', name, 'expansion', 'outer')

    def submit(self, *entries, **kwargs):
        return self.request(
            self.client.submit_shots, [dict(entry) for entry in entries], **kwargs
        )

    def expressions(self):
        """The expressions the window is left holding."""
        return self.request(self.client.get_values, raw=True)

    def test_engage_menu_prepends_ahead_of_a_compile_in_progress(self):
        app = self.app
        app.ui.pushButton_engage = QToolButton()
        RunManager.setup_engage_submission_menu(app)
        [action] = [a for a in app.engage_submission_menu.actions() if 'Prepend' in a.text()]
        [first] = self.submit({'x': 1})
        wait_for(lambda: bool(app.queue_controller.get_compiling_paths()))
        action.trigger()
        app.compiling.set()
        wait_for(lambda: len(app.compiled) == 2)
        rows = self.request(self.client.get_queue)
        self.assertEqual([row['path'] for row in rows], [app.compiled[1], self.anchor, first['path']])

    def test_prepend_bypasses_dataset_and_manual_folder_without_changing_the_campaign(self):
        app = self.app
        app.exp_config = labconfig(self.directory, naming_profiles={'Dataset': DATASET_NAMING})
        app.shot_naming_profiles = {'Standard': False, 'dataset': True}
        app.shot_naming_profile = 'dataset'
        app.shot_naming_batch_index = 8
        app.queue_compile_mode_combo.currentData = lambda: COMPILE_MODE_LAZY
        [first] = self.submit({'x': 7}, naming_profile='dataset')
        before = app.queue_controller.get_save_data()['items']
        warmups = self.submit({'x': 1}, {'x': 2}, prepend=True)
        engaged = self.request(self.client.engage, submission_mode='prepend')
        self.assertEqual(self.expressions()['x'], '7 # metres')
        for shot in engaged + warmups:
            self.assertNotIn('Batch_', shot['path'])
            self.assertNotEqual(os.path.dirname(shot['path']), self.directory)
        rows = app.queue_controller.get_save_data()['items']
        self.assertEqual(rows[3:], before)
        self.assertEqual([r['shot_id'] for r in rows[:3]], [r['shot_id'] for r in engaged + warmups])
        [next_shot] = self.submit({'x': 8}, naming_profile='dataset')
        self.assertEqual(next_shot['sequence_index'], first['sequence_index'] + 1)
        self.assertIn('Batch_08', next_shot['path'])
        with self.assertRaises(ValueError):
            self.submit({'x': 3}, prepend=True, sequence_id=first['sequence_id'])
        with self.assertRaises(ValueError):
            self.request(self.client.engage, 'prepend', dry_run=True)
        with self.assertRaises(TypeError):
            self.submit({'x': 3}, prepend='False')

    def test_new_engage_and_submit_rows_keep_the_compile_mode_they_were_given(self):
        combo = QComboBox()
        combo.addItem('Eager compile', COMPILE_MODE_EAGER)
        combo.addItem('Lazy compile', COMPILE_MODE_LAZY)
        combo.currentIndexChanged.connect(
            lambda index: RunManager.on_queue_compile_mode_changed(self.app, index)
        )
        self.app.queue_compile_mode_combo = combo

        self.request(self.client.set_compile_mode, 'lazy')
        lazy = self.request(self.client.engage) + self.submit({'x': 1})
        self.request(self.client.set_compile_mode, 'eager')
        eager = self.request(self.client.engage) + self.submit({'x': 2})
        self.request(self.client.set_compile_mode, 'lazy')
        self.app.compiling.set()
        ids = [shot['shot_id'] for shot in lazy + eager]

        def compile_states():
            status = self.request(self.client.shot_status, ids)
            return [status[shot_id]['compile'] for shot_id in ids]

        wait_for(lambda: compile_states()[-2:] == [COMPILE_COMPILED] * 2)
        self.assertEqual(compile_states(), [COMPILE_WAITING] * 2 + [COMPILE_COMPILED] * 2)

    def test_a_batch_is_distinct_shots_of_one_new_sequence_added_to_the_queue(self):
        # A submitted shot's file is not written until it compiles, so the
        # batch is numbered in one go, or its entries would all name one file
        # and overwrite each other.
        descriptors = self.submit({'x': 1}, {'x': 2}, {'x': 3})

        self.assertEqual(
            [descriptor['run_number'] for descriptor in descriptors], [0, 1, 2]
        )
        self.assertEqual(len({descriptor['path'] for descriptor in descriptors}), 3)
        self.assertEqual(
            len({descriptor['shot_id'] for descriptor in descriptors}), 3
        )
        self.assertEqual(
            len({descriptor['sequence_id'] for descriptor in descriptors}),
            1,
            'and they are one sequence',
        )
        self.assertNotEqual(
            descriptors[0]['sequence_id'],
            self.SEQUENCE['sequence_id'],
            "of its own: a first submission does not join the queue's sequence",
        )
        self.assertIn(
            self.anchor,
            self.app.queue_controller.get_queue_paths(),
            'and the shot queued when the batch arrived is queued still: a '
            'remote submission adds to the queue, never replaces it',
        )

    def test_dataset_submissions_name_shots_and_number_sets_per_batch(self):
        self.app.labscript_file = os.path.join(self.directory, 'MOT_Dataset.py')
        self.app.previous_default_output_folder = self.directory
        now = datetime.datetime(2026, 4, 21, 14, 7, 58)
        clock = types.SimpleNamespace(datetime=types.SimpleNamespace(now=lambda: now))
        batch_starts = set()
        with mock.patch.object(runmanager.compiler, 'datetime', clock):
            for batch in (8, 99):
                self.app.exp_config = labconfig(
                    self.directory,
                    output_parent_format=f'%%Y/%%m/%%d/Batch_{batch:02d}',
                    output_folder_format='Set_{sequence_index:04d}',
                    filename_prefix_format=(
                        f'%%Y_%%m_%%d_Batch_{batch:02d}_'
                        'Set_{sequence_index:04d}_Shot_{run_number:02d}_{script_basename}'
                    ),
                )
                for set_number in range(2):
                    receipts = self.submit(*({'x': shot} for shot in range(5)))
                    if set_number == 0:
                        batch_starts.add(receipts[0]['sequence_id'])
                    folder = os.path.normpath(os.path.join(
                        self.directory, 'MOT_Dataset', f'2026/04/21/Batch_{batch:02d}',
                        f'Set_{set_number:04d}',
                    ))
                    self.app.compiling.set()
                    wait_for(lambda: all(
                        os.path.normpath(receipt['path']) in self.app.compiled
                        for receipt in receipts
                    ))
                    for shot, receipt in enumerate(receipts):
                        filename = (f'2026_04_21_Batch_{batch:02d}_Set_{set_number:04d}'
                                    f'_Shot_{shot:02d}_MOT_Dataset.h5')
                        self.assertEqual(os.path.normpath(receipt['path']), os.path.join(folder, filename))
                        self.assertEqual(receipt['run_number'], shot)
                        with h5py.File(receipt['path'], 'r') as h5:
                            self.assertEqual(h5.attrs['sequence_index'], set_number)
                            self.assertEqual(h5.attrs['run number'], shot)
                            self.assertEqual(h5.attrs['n_runs'], 5)
                    now += datetime.timedelta(microseconds=1)
        self.assertEqual(len(batch_starts), 2)

    def test_the_last_set_keeps_its_filename_format_after_queue_restore(self):
        self.app.exp_config = labconfig(
            self.directory, filename_prefix_format='Shot_{run_number:02d}_{script_basename}'
        )
        self.app.queue_compile_mode_combo.currentData = lambda: COMPILE_MODE_LAZY
        first, _ = self.submit({'x': 1}, {'x': 2})
        saved_queue = self.app.queue_controller.get_save_data()
        # The first shot has finished and the next one is waiting across startup.
        saved_queue['items'] = [
            item for item in saved_queue['items'] if item['shot_id'] != first['shot_id']
        ]
        open(first['path'], 'w').close()
        saved_path = save_appconfig(
            os.path.join(self.directory, 'queue.toml'), {'queue_state': saved_queue}
        )
        self.app.sequences.clear()
        self.app.queue_controller.restore_save_data(load_appconfig(saved_path)['queue_state'])

        [added] = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)

        self.assertEqual(os.path.basename(added['path']), 'Shot_02_experiment.h5')
        self.assertEqual(added['run_no'], 2)
        [replacement] = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE)
        self.assertEqual(os.path.basename(replacement['path']), 'Shot_01_experiment.h5')
        self.assertEqual(replacement['run_no'], 1)
        self.assertTrue(os.path.exists(first['path']))

    def test_explicit_batches_claim_independent_sets_and_preserve_queued_names(self):
        self.app.labscript_file = os.path.join(self.directory, 'MOT_Dataset.py')
        self.app.exp_config = labconfig(self.directory, naming_profiles={'Dataset': DATASET_NAMING})
        self.app.shot_naming_profiles = {'Standard': False, 'dataset': True}
        self.app.queue_compile_mode_combo.currentData = lambda: COMPILE_MODE_LAZY
        now = datetime.datetime(2026, 4, 21, 14, 7, 58)
        clock = types.SimpleNamespace(datetime=types.SimpleNamespace(now=lambda: now))
        with mock.patch.object(runmanager.compiler, 'datetime', clock):
            receipts = []
            for batch, set_number in ((8, 0), (9, 0), (8, 1)):
                shots = self.submit(
                    *({'x': shot} for shot in range(5)),
                    naming_profile='Dataset', batch_index=batch,
                )
                receipts.append(shots)
                parent = os.path.join(self.directory, 'MOT_Dataset', '2026', '04', '21')
                folder = os.path.join(parent, f'Batch_{batch:02d}', f'Set_{set_number:04d}')
                for shot_number, shot in enumerate(shots):
                    stem = f'2026_04_21_Batch_{batch:02d}_Set_{set_number:04d}_Shot_{shot_number:02d}'
                    self.assertEqual(shot['path'], os.path.join(folder, stem + '_MOT_Dataset.h5'))
                    self.assertEqual(shot['run_number'], shot_number)
                now += datetime.timedelta(microseconds=1)
        first = receipts[0][0]
        self.assertEqual(len({batch[0]['sequence_id'] for batch in receipts}), 3)
        self.assertEqual(self.app.shot_naming_profile, 'Standard')
        self.assertEqual(self.app.shot_naming_batch_index, 0)
        self.assertIn(first['path'], self.app.queue_controller.get_queue_paths())
        with self.assertRaisesRegex(ValueError, 'original shot naming'):
            self.submit({'x': 6}, sequence_id=first['sequence_id'], naming_profile='Standard')
        [appended] = self.submit(
            {'x': 6}, sequence_id=first['sequence_id'], sequence_index=first['sequence_index'],
        )
        self.assertEqual(appended['path'], first['path'].replace('_Shot_00_', '_Shot_05_'))

        parent = Path(self.directory, 'MOT_Dataset', '2026', '04', '21', 'Batch_10', 'Set_0000')
        parent.mkdir(parents=True)
        original = parent / '2026_04_21_Batch_10_Set_0000_Shot_00_MOT_Dataset.h5'
        original.write_bytes(b'existing shot')
        with mock.patch.object(runmanager.compiler, 'datetime', clock):
            [engaged] = self.request(
                self.client.engage, naming_profile='Dataset', batch_index=10,
            )
        self.assertEqual(engaged['path'], str(original).replace('_Shot_00_', '_Shot_01_'))
        self.assertEqual(original.read_bytes(), b'existing shot')

    def test_invalid_explicit_naming_leaves_globals_and_queue_as_they_were(self):
        before = self.expressions()
        with self.assertRaisesRegex(ValueError, 'Unknown shot naming profile'):
            self.submit({'x': 10}, naming_profile='Missing')
        with self.assertRaisesRegex(ValueError, 'does not use a batch index'):
            self.submit({'x': 10}, naming_profile='Standard', batch_index=7)
        self.app.exp_config = labconfig(
            self.directory, naming_profiles={'out of bounds': {'output_folder_format': '../elsewhere'}},
        )
        self.app.shot_naming_profiles = {'Standard': False, 'out of bounds': False}
        with self.assertRaisesRegex(ValueError, 'inside its output parent'):
            self.submit({'x': 10}, naming_profile='out of bounds')
        self.assertEqual(self.expressions(), before)
        self.assertEqual(self.app.queue_controller.get_queue_paths(), [self.anchor])
        self.assertFalse(os.path.exists(os.path.join(self.directory, 'experiment')))

    def test_manual_folder_and_same_timestamp_do_not_reuse_a_waiting_filename(self):
        self.app.queue_compile_mode_combo.currentData = lambda: COMPILE_MODE_LAZY
        now = datetime.datetime(2026, 4, 21, 14, 7, 58)
        clock = types.SimpleNamespace(datetime=types.SimpleNamespace(now=lambda: now))
        with mock.patch.object(runmanager.compiler, 'datetime', clock):
            [first] = self.submit({'x': 1})
            [second] = self.submit({'x': 2})
        self.assertEqual(first['run_number'], 0)
        self.assertEqual(second['run_number'], 1)
        self.assertEqual(os.path.dirname(first['path']), self.directory)
        self.assertEqual(os.path.dirname(second['path']), self.directory)
        self.assertNotEqual(first['path'], second['path'])

    def test_a_batch_of_no_entries_submits_nothing_and_says_so(self):
        # A caller that generated no entries this round has asked for
        # nothing, which is not the same as asking wrongly. Nothing is made,
        # so nothing claims a filename or a run number.
        self.assertEqual(self.submit(), [])
        self.assertEqual(self.app.batches, [])

    def test_a_later_submission_joins_the_sequence_it_names(self):
        # The first batch is still compiling, so its files are not written
        # yet: the join is numbered after its shots all the same, in the
        # sequence's own folder.
        first = self.submit({'x': 1}, {'x': 2})

        second = self.submit({'x': 3}, sequence_id=first[0]['sequence_id'])

        self.assertEqual(second[0]['sequence_id'], first[0]['sequence_id'])
        self.assertEqual(second[0]['run_number'], 2)
        self.assertEqual(
            os.path.dirname(second[0]['path']), os.path.dirname(first[0]['path'])
        )
        self.assertNotIn(second[0]['path'], {d['path'] for d in first})

    def test_an_engage_joins_an_earlier_sequence_it_names(self):
        # An Engage after it starts the sequence a last-sequence Engage would join:
        self.app.previous_default_output_folder = self.directory
        first = self.request(self.client.engage)
        self.request(self.client.engage)

        joined = self.request(
            self.client.engage,
            sequence_id=first[0]['sequence_id'],
            sequence_index=first[0]['sequence_index'],
        )

        self.assertEqual(
            (joined[0]['sequence_id'], joined[0]['sequence_index']),
            (first[0]['sequence_id'], first[0]['sequence_index']),
        )
        self.assertEqual(joined[0]['run_number'], 1)

    def test_a_session_joins_its_own_sequence_when_another_shares_its_id(self):
        # A sequence_id is a timestamp to the second, so an operator's Engage
        # in the same second as a session's first batch has the same one.
        self.app.previous_default_output_folder = self.directory
        clock = types.SimpleNamespace(
            datetime=types.SimpleNamespace(now=lambda: datetime.datetime(2026, 9, 24, 12))
        )
        with mock.patch.object(runmanager.compiler, 'datetime', clock):
            first = self.submit({'x': 1})
            # Engage waits on the preparse the submission's window change starts.
            self.app.wait_until_preparse_complete()
            self.app.compile_and_queue_shots(
                main_module.SUBMISSION_MODE_NEW_SEQUENCE,
                True,
                False,
                self.app.expand_pending_shots(),
            )
            second = self.submit(
                {'x': 2},
                sequence_id=first[0]['sequence_id'],
                sequence_index=first[0]['sequence_index'],
            )

        self.assertEqual(second[0]['sequence_index'], first[0]['sequence_index'])
        self.assertEqual(second[0]['run_number'], 1)

    def test_a_joined_shot_is_named_from_its_own_globals(self):
        # The filename prefix and folder can be written in terms of a global.
        # A joined shot is named from the sequence's formats and its own
        # globals, not after the shot before it.
        self.app.exp_config = labconfig(
            self.directory,
            output_folder_format='{globals[x]}',
            filename_prefix_format='{globals[x]}_{script_basename}',
        )
        # The window shows the default folder, the one the folder format makes.
        self.app.previous_default_output_folder = self.directory
        first = self.submit({'x': 1})

        second = self.submit(
            {'x': 5},
            sequence_id=first[0]['sequence_id'],
            sequence_index=first[0]['sequence_index'],
        )

        folder = os.path.join(self.directory, 'experiment')
        self.assertEqual(
            [first[0]['path'], second[0]['path']],
            [
                os.path.join(folder, '1', '1_experiment_0.h5'),
                os.path.join(folder, '5', '5_experiment_1.h5'),
            ],
        )

    def test_a_join_is_refused_once_the_labscript_file_has_changed(self):
        # A sequence is one labscript file's shots; another file's would land
        # in its folder under its name.
        first = self.submit({'x': 1})
        self.app.labscript_file = os.path.join(self.directory, 'other.py')

        with self.assertRaises(SequenceRefused):
            self.submit(
                {'x': 2},
                sequence_id=first[0]['sequence_id'],
                sequence_index=first[0]['sequence_index'],
            )

        self.assertEqual(len(self.app.batches), 1, 'the refused batch was not queued')

    def test_a_sequence_runmanager_has_no_record_of_is_refused(self):
        # Refused rather than started afresh, which would split the session
        # quietly in two; the caller stops on this refusal.
        with self.assertRaises(SequenceRefused):
            self.submit({'x': 1}, sequence_id='20260923T101112_experiment')

        self.assertEqual(self.app.batches, [], 'nothing reached the queue')

    def test_a_submission_that_raises_has_queued_nothing_at_all(self):
        # The window is the operator's throughout, and the labscript file can
        # be cleared from it at any time. A caller told the submission failed
        # must not have shots running under identifiers it was never given.
        self.app.labscript_file = ''

        with self.assertRaises(Exception):
            self.submit({'x': 1}, {'x': 2}, {'x': 3})

        self.assertEqual(self.app.batches, [])
        self.assertEqual(self.app.queue_controller.get_queue_paths(), [self.anchor])

    def test_the_window_is_left_holding_the_last_shot_submitted(self):
        # Whoever is watching has to be able to see what is running, so the
        # globals really are set and really are left set. What is left is one
        # shot's worth of them and not every entry's at once.
        self.submit({'x': 1, 'y': 8}, {'x': 2, 'y': 9})

        self.assertEqual(
            self.expressions(), {'x': '2 # metres', 'y': '9', 'depth': '4'}
        )

    def test_nothing_is_submitted_when_a_later_entry_would_expand(self):
        # A scan left on a global the entries do not name can make an entry
        # more than one shot. The entries before it were fine and are still
        # not submitted, because a refused call leaves nothing behind.
        self.scan('y', '[1] * x')

        with self.assertRaises(Exception) as raised:
            self.submit({'x': 1}, {'x': 1}, {'x': 3})

        self.assertEqual(self.app.batches, [])
        self.assertRegex(
            str(raised.exception),
            r'\by\b',
            'the global that expanded it is named, because the scan left on '
            'it is what the caller has to go and turn off',
        )
        self.assertNotIn(
            'depth',
            str(raised.exception),
            'a global that expands into nothing did not cause this',
        )

    def test_an_error_in_the_globals_is_refused_before_anything_is_submitted(self):
        self.define(broken='1/0')

        with self.assertRaises(Exception) as raised:
            self.submit({'x': 1})

        self.assertIn('broken', str(raised.exception), 'the refusal names the global')
        self.assertEqual(self.app.batches, [])

    def test_a_global_no_active_group_has_is_refused_before_anything_is_set(self):
        with self.assertRaises(ValueError) as raised:
            self.submit({'x': 1, 'not_a_global': 2}, {'x': 3, 'not_a_global': 4})

        self.assertIn(
            'not_a_global',
            str(raised.exception),
            'the refusal names the global, which is what tells the caller the '
            'name is the problem',
        )
        self.assertEqual(self.app.batches, [])
        self.assertEqual(
            self.expressions(), {'x': '0 # metres', 'y': '2*3', 'depth': '4'}
        )

    def test_a_global_with_scan_or_jit_ticked_is_refused_before_anything_is_set(self):
        # Its shot would run the scan, or a value read at compile time, and not
        # the value filed and receipted for it.
        self.scan('y', '[5]')
        globals_file.set_field(
            self.app.globals_file, 'group', 'depth', 'jit_enabled', True
        )

        with self.assertRaises(ValueError) as raised:
            self.submit({'x': 1, 'y': 2, 'depth': 3})

        self.assertRegex(str(raised.exception), r'\bdepth\b', 'both are named')
        self.assertRegex(str(raised.exception), r'\by\b', 'both are named')
        self.assertEqual(self.app.batches, [])
        self.assertEqual(
            self.expressions(), {'x': '0 # metres', 'y': '2*3', 'depth': '4'}
        )

    def test_a_raw_expression_with_its_own_comment_is_written_as_given(self):
        # Writing back what get_values(raw=True) read must not stack the
        # comment it replaces on its own.
        self.request(self.client.set_values, {'x': '1.0  # MHz'}, raw=True)
        self.request(self.client.set_values, {'x': '1.0  # MHz'}, raw=True)

        self.assertEqual(
            self.expressions(), {'x': '1.0  # MHz', 'y': '2*3', 'depth': '4'}
        )

    def test_a_raw_expression_is_stored_as_given_and_a_comment_can_be_dropped(self):
        self.request(self.client.set_values, {'x': '1'}, raw=True)
        self.assertEqual(self.expressions()['x'], '1')

        self.request(self.client.set_values, {'x': '2 # metres'}, raw=True)
        self.request(self.client.set_values, {'x': 3})
        self.assertEqual(self.expressions()['x'], '3 # metres')
        self.request(self.client.set_values, {'x': 4}, preserve_comments=False)
        self.assertEqual(self.expressions()['x'], '4')

    def test_an_array_is_written_in_full(self):
        values = np.linspace(0, 1, 1001)
        self.request(self.client.set_values, {'y': values})

        written = self.expressions()['y']
        np.testing.assert_array_equal(eval(written, {'np': np}), values)

    def test_a_raw_value_that_is_not_text_is_refused_before_anything_is_set(self):
        with self.assertRaises(TypeError):
            self.request(self.client.set_values, {'y': '7', 'x': b'1'}, raw=True)

        self.assertEqual(
            self.expressions(), {'x': '0 # metres', 'y': '2*3', 'depth': '4'}
        )

    def test_skip_missing_writes_the_globals_that_exist_and_returns_the_rest(self):
        with self.assertRaises(ValueError):
            self.request(self.client.set_values, {'depth': 5, 'nope': 2})
        self.assertEqual(
            self.expressions(), {'x': '0 # metres', 'y': '2*3', 'depth': '4'}
        )

        skipped = self.request(
            self.client.set_values,
            {'x': 1, 'nope': 2, 'y': 3, 'gone': 4},
            skip_missing=True,
        )

        self.assertEqual(skipped, ['nope', 'gone'])
        self.assertEqual(
            self.expressions(), {'x': '1 # metres', 'y': '3', 'depth': '4'}
        )

    def test_skip_missing_ignores_the_values_of_the_globals_it_skips(self):
        skipped = self.request(
            self.client.set_values,
            {'y': '7', 'nope': None},
            raw=True,
            skip_missing=True,
        )

        self.assertEqual(skipped, ['nope'])
        self.assertEqual(
            self.expressions(), {'x': '0 # metres', 'y': '7', 'depth': '4'}
        )


def steps(record):
    """The values of a shot's record that say how far it has got."""
    return tuple(
        record[key] for key in ('compile', 'queue', 'blacs', 'lyse', 'pending')
    )


def is_legal(record):
    """Whether a record's values are a combination the table of shot_status allows."""
    compile_step, queue, blacs, lyse, pending = steps(record)
    if queue == 'not queued':
        return blacs is None and lyse is None and not pending
    if queue == 'left':
        if blacs == 'completed':
            ok = compile_step == 'compiled' and lyse in (
                'waiting', 'sent', 'rejected', 'not sent'
            )
        else:
            ok = lyse is None
        if compile_step == 'failed':
            ok = ok and blacs is None
        return ok and not pending
    return (
        queue in ('queued', 'blocked')
        and lyse == 'waiting'
        and (blacs == 'waiting' or compile_step == 'compiled')
        and compile_step != 'failed'
        and (blacs != 'rejected' or not pending)
        and (blacs != 'cancelled' or pending)
        and (queue != 'blocked' or not pending)
    )


def may_still_complete(record):
    """Whether BLACS can still complete the shot, going by runmanager's side only."""
    return (
        record['queue'] == 'queued'
        and record['blacs'] != 'rejected'
    )


class ShotStatusTests(RemoteCommandTestCase):
    """How far a submitted shot has got, and whether BLACS may still complete it.

    ``pending`` says whether the shot may still reach BLACS's 'completed': true
    while the queue would still hand its row over, or BLACS may still complete
    it, and false once the row waits on an operator. It says nothing of lyse's
    result, which a completed shot still has coming. Only the head is ever
    offered, so a row the queue will not hand over holds up every row behind it.
    """

    # Every state a queue row can be in, and whether a row in it holds up the
    # rows behind it. A cancelled row clears itself at BLACS's next request; a
    # rejected row waits.
    HOLDS_UP_THE_ROWS_BEHIND = {
        '': False,
        'running': False,
        'failed': False,
        'rejected': True,
        'cancelled': False,
    }

    def setUp(self):
        super().setUp()
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)

    def enqueue(self, shot_id, state=''):
        path = os.path.join(self.directory, f'{shot_id}.h5')
        self.app.queue_manager.enqueue(
            [{'path': path, 'shot_id': shot_id, 'compiled': True}]
        )
        for item in self.app.queue_controller._items:
            if item['shot_id'] == shot_id:
                item['state'] = state

    def queue(self, *rows):
        """A queue holding exactly these ``(shot_id, state)`` rows, in order.

        Replacing what is there rather than adding to it, because what is in front
        of a row is half of its answer.
        """
        self.app.queue_manager.restore_save_data({})
        for shot_id, state in rows:
            self.enqueue(shot_id, state=state)

    def test_a_row_behind_a_held_one_says_it_is_blocked(self):
        # The row in front is the whole of the reason: nothing behind a shot the
        # queue will not hand over can be handed over either, and a caller
        # polling for its result would otherwise wait for ever.
        for state, holds_up in sorted(self.HOLDS_UP_THE_ROWS_BEHIND.items()):
            with self.subTest(state=state):
                self.queue(('head', state), ('behind', ''))

                answer = self.request(self.client.shot_status, ['behind'])

                self.assertEqual(
                    (answer['behind']['queue'], answer['behind']['pending']),
                    ('blocked', False) if holds_up else ('queued', True),
                )

    def test_delete_shots_removes_exact_ids_and_ignores_stale_ids(self):
        for shot_id in ('failed', 'waiting-a', 'waiting-b', 'keep'):
            self.enqueue(shot_id)
        paths = {
            shot['shot_id']: shot['path'] for shot in self.request(self.client.get_queue)
        }
        for path in paths.values():
            open(path, 'w').close()
        manager = self.app.queue_manager
        manager.offer_next()
        manager.shot_finished('failed', 'failed', 'Could not arm.')

        commands = self.request(self.client.request, 'describe')['commands']
        self.assertIn('delete_shots', commands)
        self.assertEqual(
            self.request(self.client.request, 'delete_shots', shot_ids='failed'),
            [paths['failed']],
        )
        self.assertFalse(os.path.exists(paths['failed']))
        self.assertEqual(
            self.request(
                self.client.delete_shots, ['waiting-b', 'failed', 'waiting-a', 'waiting-b']
            ),
            [paths['waiting-a'], paths['waiting-b']],
        )
        self.assertEqual(
            [shot['shot_id'] for shot in self.request(self.client.get_queue)], ['keep']
        )
        self.assertTrue(os.path.exists(paths['keep']))
        self.assertFalse(os.path.exists(paths['waiting-a']))
        self.assertFalse(os.path.exists(paths['waiting-b']))
        self.assertEqual(self.request(self.client.delete_shots, 'unknown'), [])
        self.assertEqual(self.request(self.client.delete_shots, []), [])

    def test_delete_shots_refuses_an_invalid_batch_without_removing_any_row(self):
        self.enqueue('waiting')
        for value, error in (
            (None, TypeError),
            ({'waiting': True}, TypeError),
            (['waiting', 1], TypeError),
            (['waiting', ' '], ValueError),
        ):
            with self.subTest(value=value), self.assertRaises(error):
                self.request(self.client.delete_shots, value)

        self.assertEqual(
            [shot['shot_id'] for shot in self.request(self.client.get_queue)], ['waiting']
        )

    def test_delete_shots_cancels_a_running_row_until_blacs_releases_it(self):
        self.enqueue('running')
        self.enqueue('next')
        manager = self.app.queue_manager
        offered = manager.offer_next()
        path = offered['path']
        open(path, 'w').close()

        self.assertEqual(self.request(self.client.delete_shots, 'running'), [])
        status = self.request(self.client.shot_status, ['running'])['running']
        self.assertEqual((status['queue'], status['blacs']), ('queued', 'cancelled'))
        self.assertEqual(self.request(self.client.delete_shots, 'running'), [])
        self.assertTrue(os.path.exists(path))

        self.assertEqual(manager.offer_next()['shot_id'], 'next')
        self.assertFalse(os.path.exists(path))

    def test_a_completed_shots_lyse_outcome_is_recorded_whenever_it_arrives(self):
        # queue_exchange hands the file to lyse before the row is retired, so
        # the outcome can arrive either side of the shot leaving the queue.
        def lyse_and_message(shot_id):
            record = self.request(self.client.shot_status, [shot_id])[shot_id]
            return record['lyse'], record['message']

        for shot_id, outcome_first in (('before', True), ('after', False)):
            with self.subTest(shot_id=shot_id):
                self.queue((shot_id, 'running'))
                path = os.path.join(self.directory, f'{shot_id}.h5')
                self.app.queue_controller.expect_lyse(shot_id, path)
                if outcome_first:
                    self.app.queue_controller.record_lyse(path, 'rejected', 'No room.')
                    self.assertEqual(lyse_and_message(shot_id)[0], 'waiting')
                self.app.queue_manager.shot_finished(shot_id, 'completed', 'It ran.')
                if not outcome_first:
                    self.assertEqual(lyse_and_message(shot_id), ('waiting', 'It ran.'))
                    self.app.queue_controller.record_lyse(path, 'rejected', 'No room.')

                self.assertEqual(lyse_and_message(shot_id), ('rejected', 'No room.'))

    def test_a_shot_that_left_is_told_apart_by_how_it_left_and_an_unknown_id_has_no_record(self):
        # Told apart by how each left the queue, because a lyse result is
        # coming only from the shot BLACS completed.
        self.queue(('ran', 'running'), ('deleted', ''), ('emptied', ''))
        self.app.queue_manager.shot_finished('ran', 'completed')
        self.app.queue_manager.delete_rows(['deleted'])
        self.app.queue_manager.clear()

        answer = self.request(
            self.client.shot_status,
            ['ran', 'deleted', 'emptied', 'never-heard-of-it'],
        )

        self.assertEqual(
            [steps(answer[shot_id]) for shot_id in ('ran', 'deleted', 'emptied')],
            [
                ('compiled', 'left', 'completed', 'waiting', False),
                ('compiled', 'left', None, None, False),
                ('compiled', 'left', None, None, False),
            ],
            'nothing more will happen to a shot with no row, and only the one '
            'BLACS completed has a lyse result coming',
        )
        self.assertIsNone(
            answer['never-heard-of-it'],
            'runmanager answers only for the shots it has held this session',
        )

    def test_a_shots_record_advances_step_by_step_and_is_always_a_legal_one(self):
        # Four shots go through every end the queue has. At each stage their
        # records must fit the table in RunmanagerClient.shot_status, and pending
        # must say whether BLACS can still complete the shot.
        manager = self.app.queue_manager
        ids = ['retried', 'behind', 'cancelled', 'emptied']
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def compile_run_file(labscript_file, path):
            held.set()
            release.wait(5)
            return True, ''

        manager.compile_run_file_callback = compile_run_file
        since = {}

        def submit(*shot_ids):
            manager.enqueue(
                [
                    {
                        'path': os.path.join(self.directory, f'{shot_id}.h5'),
                        'shot_id': shot_id,
                        'compile_mode': COMPILE_MODE_EAGER,
                        'compiled': False,
                    }
                    for shot_id in shot_ids
                ]
            )
            manager.compile_ahead()

        def ask():
            answer = self.request(self.client.shot_status, ids)
            listed = self.request(self.client.get_queue)
            for record in [record for record in answer.values() if record] + listed:
                self.assertTrue(is_legal(record), record)
                self.assertEqual(record['pending'], may_still_complete(record), record)
            self.assertEqual(listed, [answer[record['shot_id']] for record in listed])
            return answer

        def expect(shot_id, *expected):
            """The shot has just changed, and now stands like this."""
            record = ask()[shot_id]
            self.assertEqual(steps(record), expected)
            self.assertGreater(record['since'], since.get(shot_id, 0))
            since[shot_id] = record['since']

        submit('retried', 'behind', 'cancelled')
        self.assertTrue(held.wait(5), 'the first shot is compiling')
        expect('retried', 'compiling', 'queued', 'waiting', 'waiting', True)
        expect('behind', 'waiting', 'queued', 'waiting', 'waiting', True)
        release.set()
        wait_for(
            lambda: all(
                row['compile'] == 'compiled'
                for row in self.app.queue_controller.get_queue()
            )
        )
        expect('retried', 'compiled', 'queued', 'waiting', 'waiting', True)
        expect('behind', 'compiled', 'queued', 'waiting', 'waiting', True)

        manager.offer_next()
        expect('retried', 'compiled', 'queued', 'running', 'waiting', True)
        manager.shot_finished('retried', 'aborted', 'The shot aborted.')
        expect('retried', 'compiled', 'queued', 'aborted', 'waiting', True)

        manager.offer_next()
        manager.shot_finished('retried', 'rejected', 'The shot cannot be read.')
        expect('retried', 'compiled', 'queued', 'rejected', 'waiting', False)
        self.assertEqual(
            steps(ask()['behind']), ('compiled', 'blocked', 'waiting', 'waiting', False)
        )

        manager.delete_rows(['retried'])
        expect('retried', 'compiled', 'left', 'rejected', None, False)
        self.assertEqual(
            steps(ask()['behind']), ('compiled', 'queued', 'waiting', 'waiting', True)
        )

        manager.offer_next()
        manager.shot_finished('behind', 'completed', 'The shot ran.')
        expect('behind', 'compiled', 'left', 'completed', 'waiting', False)
        path = os.path.join(self.directory, 'behind.h5')
        self.app.queue_controller.expect_lyse('behind', path)
        self.app.queue_controller.record_lyse(path, 'sent', '')
        expect('behind', 'compiled', 'left', 'completed', 'sent', False)

        manager.offer_next()
        expect('cancelled', 'compiled', 'queued', 'running', 'waiting', True)
        manager.delete_rows(['cancelled'])
        expect('cancelled', 'compiled', 'queued', 'cancelled', 'waiting', True)

        # Emptied while it compiles, so it never reached BLACS or compiled:
        release.clear()
        held.clear()
        submit('emptied')
        self.assertTrue(held.wait(5), 'the last shot is compiling')
        manager.clear()
        expect('emptied', None, 'left', None, None, False)

        manager.offer_next()
        expect('cancelled', 'compiled', 'left', 'cancelled', None, False)


class EmptyQueueTests(RemoteCommandTestCase):
    """Empty queue backs out of the work that is waiting.

    A batch is queued as rows the moment it is submitted, so emptying the queue
    takes all of it, including a shot still compiling, whose file goes when its
    compile finishes.
    """

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        # Cleanups run in reverse, so this releases the blocked compile before
        # the queue is asked to shut down.
        self.addCleanup(self.app.compiling.set)
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'default', '0')

    def test_a_batch_still_compiling_goes_with_its_files(self):
        started, written, compiled = threading.Event(), threading.Event(), []
        compile_run_file = self.app.queue_manager.compile_run_file_callback

        def compile_writing_its_file(labscript_file, path):
            compiled.append(path)
            started.set()
            result = compile_run_file(labscript_file, path)
            open(path, 'w').close()
            written.set()
            return result

        self.app.queue_manager.compile_run_file_callback = compile_writing_its_file
        descriptors = self.request(self.client.submit_shots, [{'x': 1}, {'x': 2}])
        self.assertTrue(started.wait(5), 'the first shot is compiling')

        self.request(self.client.abort)
        self.app.compiling.set()

        self.assertTrue(written.wait(5), 'and its compile finished')
        for _ in range(500):
            if not os.path.exists(descriptors[0]['path']):
                break
            time.sleep(0.01)
        self.assertEqual(self.app.queue_controller.get_queue_paths(), [])
        self.assertEqual(compiled, [descriptors[0]['path']], 'the second never compiled')
        self.assertFalse(os.path.exists(descriptors[0]['path']), 'and no file is left')


class SubmissionAnchorTests(RemoteCommandTestCase):
    """The shot each submission mode numbers its batch after.

    A mode that adds to a sequence looks for one in the queue and among the
    shots sent to BLACS, in the order the mode calls for, and starts a sequence
    of its own when neither has one. The queue empties on its own, so the last
    shot sent is what "add shots to last sequence" falls back to.
    """

    SEQUENCE = {
        'script_basename': 'experiment',
        'sequence_date': '2026-09-18',
        'sequence_index': 7,
        'sequence_id': '20260918T101112_experiment',
    }

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        self.addCleanup(self.app.compiling.set)
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'default', '0')

    def enqueue(self, name, **overrides):
        path = os.path.join(self.directory, name)
        record = {
            'path': path,
            'compiled': True,
            'run_no': 7,
            'n_runs': 8,
            'sequence_attrs': dict(self.SEQUENCE),
        }
        record.update(overrides)
        self.app.queue_manager.enqueue([record])
        return path

    def wait_until(self, predicate):
        for _ in range(500):
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_a_replacement_takes_no_name_of_a_shot_still_compiling(self):
        # That shot writes its file after the replacement is named, and then
        # deletes it, its row having gone with the Clear.
        self.enqueue('experiment_000.h5', run_no=0, n_runs=1)
        [compiling] = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)
        self.assertTrue(self.wait_until(self.app.queue_controller.get_compiling_paths))
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan', '[1, 2]')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan_enabled', True)
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'expansion', 'outer')

        replacement = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE)

        self.assertEqual([record['run_no'] for record in replacement], [0, 2])
        self.assertNotIn(compiling['path'], [record['path'] for record in replacement])

    def test_a_join_after_a_replacement_numbers_after_both_batches(self):
        self.enqueue('experiment_000.h5', run_no=0, n_runs=1)
        self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)
        self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE)
        self.app.compiling.set()
        self.assertTrue(
            self.wait_until(lambda: not self.app.queue_controller.get_compiling_paths())
        )

        later = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)

        self.assertEqual([record['run_no'] for record in later], [2])

    def test_adding_twice_before_the_first_compiles_does_not_reuse_its_numbers(self):
        # While the first batch's shot is still compiling, the second batch is
        # numbered after it, and not after the shot both were added to.
        self.enqueue('experiment_007.h5')

        first = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)
        second = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)

        self.assertEqual([record['run_no'] for record in first], [8])
        self.assertEqual([record['run_no'] for record in second], [9])
        self.assertNotEqual(first[0]['path'], second[0]['path'])

    def test_adding_to_the_last_sequence_carries_on_from_the_shot_blacs_has(self):
        # BLACS can take the last queued shot between the menu being drawn and
        # the item being clicked; the shot it was sent is the sequence the
        # operator was looking at, so the batch joins that.
        sent = os.path.join(self.directory, 'experiment_007.h5')
        self.app.queue_manager.set_last_sent_from_queue(sent, (dict(self.SEQUENCE), 7, None))

        records = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)

        self.assertEqual(
            [record['sequence_attrs']['sequence_id'] for record in records],
            [self.SEQUENCE['sequence_id']],
        )

    def test_adding_to_the_last_sequence_joins_one_still_compiling(self):
        # "Last sequence" is the one submitted last, compiled or not: its rows
        # are in the queue from the moment it is submitted.
        self.enqueue('experiment_007.h5')
        engaged = self.app.engage(main_module.SUBMISSION_MODE_NEW_SEQUENCE)

        added = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)

        self.assertEqual(
            added[0]['sequence_attrs']['sequence_id'],
            engaged[0]['sequence_attrs']['sequence_id'],
        )

    def test_adding_to_nothing_at_all_starts_a_sequence(self):
        records = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)

        self.assertEqual(
            [record['sequence_attrs']['sequence_index'] for record in records],
            [0],
            'a runmanager with nothing queued and nothing ever sent has no '
            'last sequence, so this batch is the start of one',
        )

    def test_replacing_nothing_at_all_starts_a_sequence(self):
        records = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE)

        self.assertEqual(
            [record['sequence_attrs']['sequence_index'] for record in records],
            [0],
        )

    def test_a_replacement_onto_a_row_with_no_sequence_is_refused_before_the_clear(self):
        # A row restored from a path alone has no sequence on record, and the
        # Clear would delete its file.
        path = os.path.join(self.directory, 'experiment_007.h5')
        open(path, 'w').close()
        self.app.queue_manager.restore_save_data({'items': [path]})

        with self.assertRaises(SequenceRefused):
            self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE)

        self.assertEqual(self.app.queue_controller.get_queue_paths(), [path])
        self.assertTrue(os.path.exists(path))

    def test_the_queue_is_read_once_for_the_sequence_being_added_to(self):
        # BLACS empties the queue on the server thread while a batch is made,
        # so a second read could say it is empty and turn "add shots to last
        # sequence" into a new sequence, silently. The batch acts on one read.
        queued = self.enqueue('experiment_007.h5')
        answers = [queued]
        self.app.get_queue_append_filepath = (
            lambda: answers.pop(0) if answers else None
        )

        records = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE)

        self.assertEqual(
            [record['sequence_attrs']['sequence_id'] for record in records],
            [self.SEQUENCE['sequence_id']],
            'the batch joined the sequence the queue named when the mode was '
            'chosen',
        )

    def test_a_replacement_batch_joins_the_sequence_blacs_is_running(self):
        # "Empty queue, then add shots to last sequence" replaces the work
        # that is waiting, so the sequence it joins is the one BLACS is
        # running -- not the one the shots about to be deleted belong to.
        sent = self.enqueue('experiment_007.h5')
        self.app.queue_manager.set_last_sent_from_queue(sent)
        self.enqueue(
            'later_000.h5',
            sequence_attrs=dict(self.SEQUENCE, sequence_id='20260918T140000_experiment'),
        )

        records = self.app.engage(main_module.SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE)

        self.assertEqual(
            [record['sequence_attrs']['sequence_id'] for record in records],
            [self.SEQUENCE['sequence_id']],
        )
        self.assertEqual(
            self.app.queue_controller.get_queue_paths(),
            [record['path'] for record in records],
            'and the work that was waiting was thrown away, which is the '
            'other half of what the mode offers',
        )
        self.assertEqual(
            [record['run_no'] for record in records],
            [0],
            'the replacement takes back the run numbers the deleted shots '
            'gave up, rather than carrying on past them',
        )

    def test_a_remote_engage_carries_out_the_mode_and_receipts_each_shot(self):
        self.enqueue('experiment_007.h5')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan', '[1, 2]')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan_enabled', True)
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'expansion', 'outer')

        receipts = self.request(
            self.client.engage, SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE
        )

        sequence_id = self.SEQUENCE['sequence_id']
        self.assertEqual(
            [(receipt['sequence_id'], receipt['run_number']) for receipt in receipts],
            [(sequence_id, 0), (sequence_id, 1)],
            'the replacement joined the sequence that was queued, from 0 again',
        )
        self.assertEqual(
            [row['shot_id'] for row in self.request(self.client.get_queue)],
            [receipt['shot_id'] for receipt in receipts],
            'and the queue lists those shots and nothing it replaced',
        )


class ShuffledEngageTests(RemoteCommandTestCase):
    """Engaging a scan with the shuffle button down, or an axis's box checked.

    The batch is queued in the order the shuffle chose, and each shot's globals
    travel with it, so a file is never named for one set of parameters and run
    with another.
    """

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        # A shuffle this test can say the answer to. Reversing is a
        # permutation of three shots like any other, and the only one whose
        # result can be written down.
        patcher = mock.patch.object(
            runmanager.expander.random, 'shuffle', lambda sequence: sequence.reverse()
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.addCleanup(self.app.compiling.set)
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'default', '0')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan', '[1, 2, 3]')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan_enabled', True)
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'expansion', 'outer')
        self.app.exp_config = labconfig(
            self.directory, filename_prefix_format='{globals[x]}_{script_basename}'
        )

    def engage(self):
        """Press Engage, and hand back the records that reached the queue."""
        self.app.wait_until_preparse_complete()
        # Down once the axes are listed: a new axis takes its box from the
        # button, and here only the batch is to be shuffled.
        self.app.ui.pushButton_shuffle.checkState = lambda: Qt.CheckState.Checked
        self.app.on_engage_clicked()
        self.assertEqual(self.app.said, [], 'Engage put nothing in the output box')
        self.assertEqual(len(self.app.batches), 1)
        return self.app.batches[0]

    def test_a_shuffled_batch_keeps_each_shot_named_for_the_globals_it_carries(self):
        records = self.engage()

        self.assertEqual(
            [
                (
                    os.path.basename(record['path']).split('_')[0],
                    record['frozen_globals']['x'],
                )
                for record in records
            ],
            [('3', '3'), ('2', '2'), ('1', '1')],
            'in the order the shuffle chose, each file named for the globals '
            'compiled into it',
        )

    def test_an_axis_is_shuffled_only_when_its_shuffle_box_is_checked(self):
        self.app.wait_until_preparse_complete()
        box = self.app.axes_model.item(0, self.app.AXES_COL_SHUFFLE)

        def scan():
            return [shot['x'] for shot, _ in self.app.expand_pending_shots()]

        self.assertEqual(scan(), [1, 2, 3], 'an unchecked axis keeps its order')
        box.setCheckState(Qt.CheckState.Checked)
        self.assertEqual(scan(), [3, 2, 1], 'and a checked one is shuffled')


class CompileOnlyEngageTests(RemoteCommandTestCase):
    """Engage with BLACS unticked compiles the batch where runmanager removes it.

    The shots are never run, so they are not a sequence and leave nothing in
    the shot output folder."""

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan', '[1, 2]')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan_enabled', True)
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'expansion', 'outer')
        self.app.ui.checkBox_run_shots.isChecked = lambda: False

    def test_the_shots_are_compiled_and_go_nowhere(self):
        self.app.compiling.set()
        self.app.wait_until_preparse_complete()
        stored = sorted(os.listdir(self.directory))

        self.app.on_engage_clicked()
        # The worker compiles the whole batch before it closes:
        self.app.queue_manager.shutdown()

        self.assertEqual(self.app.said, [])
        self.assertEqual(len(self.app.compiled), 2)
        self.assertTrue(all(os.path.isfile(path) for path in self.app.compiled))
        self.assertTrue(
            all(
                os.path.commonpath([path, self.app.scratch_dir.name])
                == self.app.scratch_dir.name
                for path in self.app.compiled
            )
        )
        self.assertEqual(
            sorted(os.listdir(self.directory)),
            stored,
            'and no sequence was claimed and no output folder touched',
        )
        self.assertEqual(self.app.queue_controller.get_queue_paths(), [])
        self.assertEqual(self.app.sent_to_runviewer, [])
        [batch] = self.app.batches
        records = self.request(self.client.shot_status, [r['shot_id'] for r in batch])
        self.assertEqual(
            [steps(record) for record in records.values()],
            [('compiled', 'not queued', None, None, False)] * 2,
        )
        self.assertEqual(
            [record['path'] for record in records.values()], self.app.compiled
        )

    def test_a_shot_that_fails_to_compile_leaves_no_file(self):
        self.app.compile_result = (False, 'NameError: name "z" is not defined')
        self.app.compiling.set()
        receipts = self.request(self.client.engage)
        shot_ids = [receipt['shot_id'] for receipt in receipts]

        wait_for(
            lambda: all(
                record['compile'] == 'failed'
                for record in self.request(self.client.shot_status, shot_ids).values()
            )
        )
        self.assertEqual([os.path.exists(r['path']) for r in receipts], [False, False])


class DryRunTests(RemoteCommandTestCase):
    """A dry run compiles every shot of an Engage and runs none.

    Its shots are compiled as with 'BLACS' unticked, whatever the box says,
    and only while no queued shot is waiting to compile."""

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        self.addCleanup(self.app.compiling.set)
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan', '[1, 2, 3]')
        globals_file.set_field(
            self.app.globals_file, 'group', 'x', 'scan_enabled', True
        )
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'expansion', 'outer')

    def test_a_dry_run_queues_nothing_and_leaves_the_last_sequence_as_it_was(self):
        real = self.request(self.client.engage)
        dry = self.request(self.client.engage, dry_run=True)
        joined = self.request(self.client.engage, SUBMISSION_MODE_LAST_SEQUENCE)

        queued = self.app.queue_controller.get_queue_paths()
        self.assertFalse({receipt['path'] for receipt in dry} & set(queued))
        self.assertEqual(
            {(r['sequence_id'], r['sequence_index']) for r in joined},
            {(real[0]['sequence_id'], real[0]['sequence_index'])},
        )
        self.assertEqual([r['run_number'] for r in joined], [3, 4, 5])

    def test_queued_shots_compile_before_a_dry_runs_remaining_shots(self):
        dry = self.request(self.client.engage, dry_run=True)
        # The dry run's first shot is compiling when the queued batch is engaged:
        wait_for(
            lambda: self.request(self.client.shot_status, [dry[0]['shot_id']])[
                dry[0]['shot_id']
            ]['compile'] == 'compiling'
        )
        real = self.request(self.client.engage)
        self.app.compiling.set()
        wait_for(lambda: len(self.app.compiled) == 6)

        self.assertEqual(
            self.app.compiled,
            [dry[0]['path']]
            + [r['path'] for r in real]
            + [r['path'] for r in dry[1:]],
        )


class OutputTabApp(SubmittingApp):
    """SubmittingApp with runmanager's output tab, whose error icon the tests read."""

    set_output_tab_error = RunManager.set_output_tab_error

    def __init__(self, directory):
        super().__init__(directory)
        self.main_ui = load_main_ui()
        self.ui.tabWidget = self.main_ui.tabWidget
        self.ui.tab_output = self.main_ui.tab_output
        self.output_tab_tooltip = ''
        # As connect_signals connects it:
        self.queue_manager.compileFailed.connect(self.set_output_tab_error)


class OutputTabErrorTests(RemoteCommandTestCase):
    """The output tab's error icon, which an error that stops a shot shows."""

    def make_app(self):
        return OutputTabApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        self.addCleanup(self.app.compiling.set)
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'default', '1')

    def shown_error(self):
        """The output tab's error tooltip, or None while it shows no error."""
        tab_widget = self.app.ui.tabWidget
        index = tab_widget.indexOf(self.app.ui.tab_output)
        if tab_widget.tabBar().tabStatusIcon(index).isNull():
            return None
        return tab_widget.tabToolTip(index)

    def test_a_jit_global_that_fails_as_its_shot_is_written_shows_an_error(self):
        # A JIT global is evaluated again as its shot's file is written, which for
        # a lazy shot is when BLACS asks for it:
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'jit_enabled', True)
        self.app.queue_compile_mode_combo.currentData = lambda: COMPILE_MODE_LAZY
        self.request(self.client.engage)
        self.assertIsNone(self.shown_error())

        globals_file.set_field(self.app.globals_file, 'group', 'x', 'default', '1/0')
        self.app.queue_manager.compile_next_in_background()

        wait_for(lambda: self.shown_error() is not None)

    def test_a_remote_engage_that_fails_shows_its_error_until_one_succeeds(self):
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'default', '1/0')
        with self.assertRaises(Exception):
            self.request(self.client.engage)
        self.assertIsNotNone(self.shown_error())

        globals_file.set_field(self.app.globals_file, 'group', 'x', 'default', '1')
        self.request(self.client.engage)
        self.assertIsNone(self.shown_error())


class CompileErrorTests(RemoteCommandTestCase):
    """What a remote caller is told when a compile fails.

    A queued shot that fails leaves the queue with the error as its message,
    and test_compile, which queues nothing, answers with it.
    """

    ERROR = 'NameError: name "z" is not defined'

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'default', '0')
        self.app.compile_result = (False, self.ERROR)
        self.app.compiling.set()

    def test_a_shot_that_fails_to_compile_leaves_the_queue_with_its_error(self):
        [receipt] = self.request(self.client.engage)
        shot_id = receipt['shot_id']
        wait_for(
            lambda: self.app.queue_controller.get_shot_statuses([shot_id])[shot_id][
                'compile'
            ] == 'failed'
        )

        record = self.request(self.client.shot_status, [shot_id])[shot_id]

        self.assertEqual(record['queue'], 'left')
        self.assertIn(self.ERROR, record['message'])
        self.assertEqual(self.request(self.client.get_queue), [])

    def test_a_batch_not_queued_compiles_past_a_shot_that_fails(self):
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan', '[1, 2]')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan_enabled', True)
        self.app.ui.checkBox_run_shots.isChecked = lambda: False

        def compile_run_file(labscript_file, path):
            self.app.compiled.append(path)
            if len(self.app.compiled) == 1:
                return False, self.ERROR
            return True, ''

        self.app.queue_manager.compile_run_file_callback = compile_run_file
        failed, compiled = [receipt['shot_id'] for receipt in self.request(self.client.engage)]
        wait_for(
            lambda: self.app.queue_controller.get_shot_statuses([compiled])[compiled][
                'compile'
            ] == 'compiled'
        )

        records = self.request(self.client.shot_status, [failed, compiled])

        self.assertEqual(records[failed]['compile'], 'failed')
        self.assertIn(self.ERROR, records[failed]['message'])
        self.assertTrue(os.path.isfile(records[compiled]['path']))
        for record in records.values():
            self.assertEqual(record['queue'], 'not queued')
            self.assertTrue(is_legal(record), record)

    def test_a_test_compile_answers_with_the_error_and_queues_nothing(self):
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan', '[1, 2]')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'scan_enabled', True)
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'expansion', 'outer')
        stored = sorted(os.listdir(self.directory))

        answer = self.request(self.client.test_compile)

        self.assertEqual(answer['success'], False)
        self.assertEqual(answer['error'], self.ERROR)
        self.assertEqual(self.app.compiled, [answer['path']])
        with h5py.File(answer['path'], 'r') as f:
            self.assertEqual(f['globals'].attrs['x'], 1, 'it is the first shot')
        self.assertEqual(self.request(self.client.get_queue), [])
        self.assertEqual(
            sorted(os.listdir(self.directory)),
            stored,
            'and no sequence was claimed and no output folder touched',
        )


class DisabledScanTests(RemoteCommandTestCase):
    """A scan disabled remotely no longer expands the shots compiled."""

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        for field, value in [
            ('default', '0'), ('scan', '[1, 2]'), ('scan_enabled', True), ('expansion', 'outer')
        ]:
            globals_file.set_field(self.app.globals_file, 'group', 'x', field, value)
        self.app.compiling.set()

    def test_a_scan_disabled_remotely_then_compiled_runs_the_default(self):
        self.app.wait_until_preparse_complete()
        # The preparse that would drop the scan's axis does not run, so the
        # axes still list it:
        self.app.wait_until_preparse_complete = lambda: None
        self.request(self.client.set_scan_enabled, {'x': False})

        answer = self.request(self.client.test_compile)

        self.assertTrue(answer['success'])
        with h5py.File(answer['path'], 'r') as f:
            self.assertEqual(f['globals'].attrs['x'], 0)


class GlobalEditTests(RemoteCommandTestCase):
    """Expansions, units, and adding and deleting globals, in the file and in a tab."""

    def make_app(self):
        return SubmittingApp(self.directory)

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        super().setUp()
        self.addCleanup(self.app.compiling.set)
        runmanager.new_global(self.app.globals_file, 'group', 'x')
        globals_file.set_field(self.app.globals_file, 'group', 'x', 'units', 'MHz')

    def test_an_expansion_set_remotely_is_read_back(self):
        self.request(self.client.set_expansions, {'x': 'outer'})

        self.assertEqual(self.request(self.client.get_expansions), {'x': 'outer'})
        with self.assertRaises(TypeError):
            self.request(self.client.set_expansions, {'x': 1})

    def test_units_are_read(self):
        self.assertEqual(self.request(self.client.get_units), {'x': 'MHz'})

    def test_globals_created_remotely_are_made_as_given_and_all_or_none(self):
        path = self.app.globals_file
        created = self.request(
            self.client.new_globals,
            path,
            'group',
            {'y': {'value': '2*3', 'units': 'm', 'scan': '[1, 2]', 'scan_enabled': True}},
        )

        self.assertEqual(
            created,
            {
                'y': {
                    'value': '2*3',
                    'units': 'm',
                    'scan': '[1, 2]',
                    'scan_enabled': True,
                    'jit_enabled': False,
                    'expansion': 'outer',
                }
            },
        )
        self.assertEqual(self.request(self.client.get_scans, raw=True)['y'], '[1, 2]')
        self.assertEqual(self.request(self.client.get_units)['y'], 'm')
        with self.assertRaises(globals_file.GlobalsFileError):
            self.request(self.client.new_globals, path, 'group', {'z': {}, 'y': {}})
        self.assertNotIn('z', self.request(self.client.get_values), 'none was made')

    def test_a_global_deleted_remotely_is_gone_and_an_unknown_one_is_refused(self):
        self.request(self.client.delete_global, 'x')

        self.assertEqual(self.request(self.client.get_values, raw=True), {})
        with self.assertRaises(ValueError):
            self.request(self.client.delete_global, 'x')

    def test_edits_to_a_group_open_in_a_tab_show_in_the_tab(self):
        tabs = FingerTabWidget(None)
        # deleteLater needs an event loop, so its posted deletion is sent here:
        self.addCleanup(
            QCoreApplication.sendPostedEvents, None, QEvent.Type.DeferredDelete.value
        )
        self.addCleanup(tabs.deleteLater)
        path = self.app.globals_file
        tab = GroupTab(tabs, path, 'group')
        self.app.currently_open_groups[path, 'group'] = tab

        self.request(
            self.client.new_globals, path, 'group', {'y': {'value': '2', 'units': 'm'}}
        )
        self.request(self.client.set_expansions, {'y': 'outer'})
        self.request(self.client.delete_global, 'x')

        shown = {
            column: tab.get_global_item_by_name('y', column).text()
            for column in (tab.GLOBALS_COL_UNITS, tab.GLOBALS_COL_EXPANSION)
        }
        self.assertEqual(
            shown, {tab.GLOBALS_COL_UNITS: 'm', tab.GLOBALS_COL_EXPANSION: 'outer'}
        )
        with self.assertRaises(LookupError):
            tab.get_global_item_by_name('x', tab.GLOBALS_COL_NAME)


def groups_window(paths):
    """The window without its startup, with these globals files open.

    Stood in for are the signal that connect_signals wires, and the preparse,
    by doing at once what it does to ``n_shots``."""
    app = RunManager.__new__(RunManager)
    app.ui = load_main_ui()
    app.currently_open_groups = {}
    app._default_shot_lock = threading.RLock()
    app._default_shot_generation = 0
    app._default_shot_ready = None
    app.preparse_globals_required = queue.Queue()
    app.on_groups_model_active_changed_recursion_depth = 0
    app.queue_manager = FakeApp().queue_manager
    app.setup_groups_tab()
    app.groups_model.itemChanged.connect(app.on_groups_model_item_changed)
    app.groups_model_item_changed_disconnected = main_module.DisconnectContextManager(
        app.groups_model.itemChanged, app.on_groups_model_item_changed
    )
    for path in paths:
        app.open_globals_file(path)

    def wait_until_preparse_complete():
        active_groups = inmain(app.get_active_groups, interactive=False)
        app.n_shots = len(app.parse_globals(active_groups, raise_exceptions=False)[1])

    app.wait_until_preparse_complete = wait_until_preparse_complete
    return app


class ShotNamingControlsTests(RemoteCommandTestCase):
    def make_app(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        app = groups_window([])
        app.queue_controller = app.queue_manager.controller
        app.exp_config = labconfig(self.directory, naming_profiles={'Dataset': DATASET_NAMING})
        app.output_box = types.SimpleNamespace(output=lambda *args, **kwargs: None)
        app.previous_default_output_folder = ''
        app.n_shots = 5
        app.setup_shot_naming()
        app.ui.combo_shot_naming.currentTextChanged.connect(app.on_shot_naming_changed)
        app.ui.spin_naming_batch.valueChanged.connect(app.on_shot_naming_changed)
        app.ui.lineEdit_shot_output_folder.textChanged.connect(app.on_shot_output_folder_text_changed)
        app.ui.lineEdit_labscript_file.textChanged.connect(app.on_labscript_file_text_changed)
        app.ui.lineEdit_labscript_file.setText(os.path.join(self.directory, 'experiment.py'))
        return app

    def test_profile_api_and_widgets_share_a_non_consuming_preview(self):
        commands = self.request(self.client.request, 'describe')['commands']
        self.assertTrue({'get_shot_naming', 'set_shot_naming'}.issubset(commands))
        options = self.request(self.client.get_shot_naming)
        self.assertEqual(options['profiles'], {'Standard': False, 'dataset': True})
        self.assertEqual(options['profile'], 'Standard')
        self.request(self.client.set_shot_output_folder, os.path.join(self.directory, 'manual'))
        self.assertTrue(self.request(self.client.get_shot_naming)['manual_folder'])
        selected = self.request(self.client.set_shot_naming, 'Dataset', 7)
        self.assertFalse(selected['manual_folder'])
        self.assertIsNone(selected['preview_error'])
        self.assertEqual(self.app.ui.combo_shot_naming.currentText(), 'dataset')
        self.assertEqual(self.app.ui.spin_naming_batch.value(), 7)
        self.assertIn(os.path.join('Batch_07', 'Set_0000'), selected['next_path'])
        self.assertTrue(selected['next_path'].endswith('Batch_07_Set_0000_Shot_00_experiment.h5'))
        self.assertEqual(self.app.ui.lineEdit_shot_naming_preview.text(), selected['next_path'])
        self.app.ui.spin_naming_batch.setValue(8)
        self.assertEqual(self.request(self.client.get_shot_naming)['batch_index'], 8)
        self.app.ui.combo_shot_naming.setCurrentText('Standard')
        self.assertIsNone(self.request(self.client.get_shot_naming)['batch_index'])
        self.app.ui.combo_shot_naming.setCurrentText('dataset')
        self.assertEqual(self.request(self.client.get_shot_naming)['batch_index'], 8)
        with self.assertRaisesRegex(ValueError, 'nonnegative integer'):
            self.request(self.client.set_shot_naming, 'Dataset', -1)
        self.assertFalse(os.path.exists(os.path.join(self.directory, 'experiment')))


class DefaultShotControlsTests(RemoteCommandTestCase):
    def test_prepend_defaults_freezes_overrides_and_reserves_daily_numbers_across_restart(self):
        app = self.app
        app.exp_config = labconfig(self.directory, filename_prefix_format='{globals[x]}_default')
        script = Path(self.directory, 'standard.py')
        script.touch()
        self.request(self.client.set_default_labscript_file, str(script))
        self.request(self.client.set_compile_mode, 'lazy')
        path = os.path.join(self.directory, 'globals.toml')
        globals_file.new_globals_file(path)
        runmanager.new_group(path, 'group')
        runmanager.new_global(path, 'group', 'x')
        globals_file.set_field(path, 'group', 'x', 'default', '99')
        app.get_active_groups = lambda interactive: {'group': path}
        app.queue_manager.set_paused(True)
        first = self.request(self.client.prepend_default_shots, 2, values={'x': 1})
        saved = save_appconfig(
            Path(self.directory, 'queue.toml'), {'queue_state': app.queue_controller.get_save_data()}
        )
        app.sequences.clear()
        app.queue_manager.restore_save_data(load_appconfig(saved)['queue_state'])
        [second] = self.request(self.client.prepend_default_shots, 1, values={'x': 2})
        self.assertEqual([r['run_number'] for r in first + [second]], [0, 1, 2])
        self.assertEqual(self.request(self.client.queue_exchange)['state'], 'paused')
        self.assertEqual(self.request(self.client.get_values)['x'], 99)
        self.assertIsNone(app.get_queue_append_filepath())
        app.queue_manager.set_paused(False)
        for record, x in zip([second] + first, [2, 1, 1]):
            self.assertEqual(self.request(self.client.queue_exchange)['state'], 'pending')
            wait_for(lambda: app.queue_controller.get_queue()[0]['compile'] == COMPILE_COMPILED)
            offered = self.request(self.client.queue_exchange)
            self.assertEqual(offered['shot_id'], record['shot_id'])
            with h5py.File(record['path'], 'r') as shot:
                self.assertEqual(shot.attrs['sequence_index'], -1)
                self.assertEqual(shot.attrs['shot_id'], record['shot_id'])
                self.assertEqual(shot['globals'].attrs['x'], x)
            app.queue_manager.shot_finished(record['shot_id'], 'completed')
        self.assertIsNone(app.queue_controller.get_queue_state()['last_sent_from_queue'])

    def test_prepend_defaults_during_idle_compile_and_abort_after_failure(self):
        app = self.app
        app.child_ready = threading.Event()
        submit = self.client.prepend_default_shots
        with self.assertRaises(FileNotFoundError):
            self.request(submit, 1)
        script = Path(self.directory, 'idle.py')
        script.touch()
        self.request(self.client.set_default_labscript_file, str(script))
        self.request(self.client.set_empty_queue_policy, 'default_labscript')
        for count in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                self.request(submit, count)
        with self.assertRaises(ValueError):
            self.request(submit, 1, values={'unknown': 1})
        self.assertEqual(self.request(self.client.get_queue), [])
        started = queue.Queue()
        release = threading.Event()
        self.addCleanup(release.set)

        def compile_shot(script, path):
            started.put(path)
            return release.wait(10), ''

        app.queue_manager.compile_run_file_callback = compile_shot
        self.request(self.client.queue_exchange)
        wait_for(lambda: not started.empty())
        idle = started.get_nowait()
        a, b = self.request(submit, 2)
        self.assertEqual(len({idle, a['path'], b['path']}), 3)
        release.set()
        wait_for(lambda: all(r['compile'] == COMPILE_COMPILED for r in app.queue_controller.get_queue()))
        offer = self.request(self.client.queue_exchange)
        self.assertEqual(offer['shot_id'], a['shot_id'])
        wait_for(lambda: not os.path.exists(idle))
        self.request(self.client.queue_exchange, dict(offer, status='failed'), False)
        self.request(self.client.abort)
        self.assertFalse(os.path.exists(b['path']))
        self.assertTrue(os.path.exists(a['path']))
        self.assertEqual(self.request(self.client.queue_exchange)['shot_id'], a['shot_id'])

    def make_app(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        app = groups_window([])
        app.queue_controller = app.queue_manager.controller
        app.setup_queue_tab()
        app.exp_config = labconfig(self.directory)
        app.sequences = {}
        app._default_shot_preparing = False
        app.output_box = types.SimpleNamespace(output=lambda *args, **kwargs: None)
        app.queue_manager.prepare_run_file_callback = app.prepare_queue_shot
        app.ui.lineEdit_default_labscript_file.textChanged.connect(
            app.on_default_labscript_file_text_changed
        )
        app.queue_empty_policy_combo.currentIndexChanged.connect(app.on_queue_empty_policy_changed)
        app.queue_compile_mode_combo.currentIndexChanged.connect(app.on_queue_compile_mode_changed)
        return app

    def test_compile_mode_syncs_with_the_queue_tab_and_rejects_invalid_inputs(self):
        commands = self.request(self.client.request, 'describe')['commands']
        self.assertTrue({'get_compile_mode', 'set_compile_mode'}.issubset(commands))
        self.assertEqual(self.request(self.client.get_compile_mode), 'eager')
        self.assertEqual(self.request(self.client.set_compile_mode, 'lazy'), 'lazy')
        combo = self.app.queue_compile_mode_combo
        self.assertEqual(combo.currentText(), 'Lazy compile')
        for invalid in ('', 'Lazy', 'junk'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.request(self.client.set_compile_mode, invalid)
        with self.assertRaises(TypeError):
            self.request(self.client.set_compile_mode, None)
        self.assertEqual(self.request(self.client.get_compile_mode), 'lazy')
        self.assertEqual(combo.currentText(), 'Lazy compile')
        combo.setCurrentIndex(combo.findData(COMPILE_MODE_EAGER))
        self.assertEqual(self.request(self.client.get_compile_mode), 'eager')

    def test_changing_compile_mode_during_default_compilation_keeps_default_cycling(self):
        script = Path(self.directory, 'default.py')
        script.touch()
        self.request(self.client.set_default_labscript_file, str(script))
        self.request(self.client.set_empty_queue_policy, 'default_labscript')
        self.app.analysis_submission = types.SimpleNamespace(notify_shot_complete=lambda path: None)
        started = queue.Queue()
        release = threading.Event()
        self.addCleanup(release.set)

        def compile_default(labscript_file, path):
            started.put(path)
            return release.wait(10), ''

        self.app.queue_manager.compile_run_file_callback = compile_default
        self.assertEqual(self.request(self.client.queue_exchange)['state'], 'none')
        wait_for(lambda: not started.empty())
        first_path = started.get_nowait()
        self.request(self.client.set_compile_mode, 'lazy')
        release.set()
        wait_for(lambda: self.app._default_shot_ready is not None)
        first = self.request(self.client.queue_exchange)
        self.assertEqual(first['path'], first_path)
        outcome = dict(first, status='completed')
        self.assertEqual(self.request(self.client.queue_exchange, outcome=outcome)['state'], 'none')
        wait_for(lambda: self.app._default_shot_ready is not None)
        second = self.request(self.client.queue_exchange)
        self.assertEqual(second['path'], started.get_nowait())
        self.assertNotEqual(first['shot_id'], second['shot_id'])

    def test_default_shot_commands_sync_with_the_queue_tab_and_validate(self):
        script = os.path.join(self.directory, 'default.py')
        open(script, 'w').close()
        commands = self.request(self.client.request, 'describe')['commands']
        self.assertTrue({
            'get_default_labscript_file', 'set_default_labscript_file',
            'get_empty_queue_policy', 'set_empty_queue_policy',
        }.issubset(commands))
        self.assertEqual(self.request(self.client.set_default_labscript_file, script), script)
        widget = self.app.ui.lineEdit_default_labscript_file
        self.assertEqual(widget.text(), script)
        self.assertEqual(self.request(self.client.set_empty_queue_policy, 'default_labscript'),
                         'default_labscript')
        combo = self.app.queue_empty_policy_combo
        self.assertEqual(combo.currentText(), 'Send default shot')

        with self.assertRaises(FileNotFoundError):
            self.request(
                self.client.set_default_labscript_file, os.path.join(self.directory, 'missing.py')
            )
        with self.assertRaises(ValueError):
            self.request(self.client.set_empty_queue_policy, 'invalid')
        self.assertEqual(self.request(self.client.get_default_labscript_file), script)
        self.assertEqual(self.request(self.client.get_empty_queue_policy), 'default_labscript')

        combo.setCurrentIndex(combo.findData('nothing'))
        widget.clear()
        self.assertEqual(self.request(self.client.get_empty_queue_policy), 'nothing')
        self.assertEqual(self.request(self.client.get_default_labscript_file), '')
        self.request(self.client.set_default_labscript_file, script)
        self.assertEqual(self.request(self.client.set_default_labscript_file, ''), '')
        self.assertEqual(widget.text(), '')
        self.request(self.client.set_empty_queue_policy, 'default_labscript')
        self.assertEqual(self.request(self.client.queue_exchange)['state'], 'none')

    def test_setting_changes_discard_default_shots_even_during_compilation(self):
        a, b = (os.path.join(self.directory, f'{name}.py') for name in ('a', 'b'))
        for script in (a, b):
            open(script, 'w').close()
        self.request(self.client.set_default_labscript_file, a)
        self.request(self.client.set_empty_queue_policy, 'default_labscript')
        started = queue.Queue()
        previewed = queue.Queue()
        release = threading.Event()
        self.addCleanup(release.set)

        def compile_shot(labscript_file, path):
            started.put(path)
            return release.wait(10), ''

        self.app.queue_manager.compile_run_file_callback = compile_shot
        self.app.queue_manager.send_to_runviewer_callback = previewed.put
        self.app.ui.checkBox_view_shots.setChecked(True)
        changes = (
            (self.client.set_default_labscript_file, b, a),
            (self.client.set_empty_queue_policy, 'nothing', 'default_labscript'),
        )
        for setter, changed, restored in changes:
            with self.subTest(setting=setter.__name__):
                release.clear()
                self.assertEqual(self.request(self.client.queue_exchange)['state'], 'none')
                wait_for(lambda: not started.empty())
                old_path = started.get_nowait()
                self.request(setter, changed)
                self.request(setter, restored)
                release.set()
                wait_for(lambda: not self.app._default_shot_preparing)
                self.assertFalse(os.path.exists(old_path))

        self.request(self.client.queue_exchange)
        wait_for(lambda: self.app._default_shot_ready is not None)
        ready_path = started.get_nowait()
        self.request(self.client.set_default_labscript_file, b)
        self.assertFalse(os.path.exists(ready_path))
        self.assertTrue(previewed.empty())
        self.assertEqual(self.request(self.client.queue_exchange)['state'], 'none')
        wait_for(lambda: self.app._default_shot_ready is not None)

        def refresh_queue():
            acquired = self.app._default_shot_lock.acquire(blocking=False)
            refreshes.append(acquired)
            if acquired:
                self.app._default_shot_lock.release()
            self.app.refresh_queue_tab()

        refreshes = []
        self.app.queue_manager.queueChanged.connect(
            lambda: inmain(refresh_queue), Qt.ConnectionType.DirectConnection
        )
        offered = self.request(self.client.queue_exchange)
        self.assertEqual(refreshes, [True])
        with h5py.File(offered['path'], 'r') as shot:
            self.assertEqual(shot.attrs['script_basename'], 'b')
        wait_for(lambda: not previewed.empty())
        self.assertEqual(previewed.get_nowait(), offered['path'])


class WindowFieldTests(RemoteCommandTestCase):
    def make_app(self):
        return groups_window([])

    def test_an_empty_file_or_folder_field_reads_as_empty(self):
        self.assertEqual(self.request(self.client.get_labscript_file), '')
        self.assertEqual(self.request(self.client.get_shot_output_folder), '')


class GroupActivationTests(RemoteCommandTestCase):
    """Groups of the same name in two open files are told apart by file."""

    def make_app(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        self.files = [os.path.join(directory, name) for name in ('a.toml', 'b.toml')]
        for path in self.files:
            globals_file.new_globals_file(path)
            runmanager.new_group(path, 'g')
        return groups_window(self.files)

    def test_groups_are_listed_by_file_and_activated_by_file(self):
        file_a, file_b = self.files
        self.assertEqual(
            self.request(self.client.get_groups),
            {file_a: {'g': False}, file_b: {'g': False}},
        )

        self.request(self.client.set_groups_active, {file_a: {'g': True}})

        self.assertEqual(
            self.request(self.client.get_groups),
            {file_a: {'g': True}, file_b: {'g': False}},
        )
        # Each valid half would succeed alone, so only the unknown group stops it:
        with self.assertRaises(ValueError):
            self.request(
                self.client.set_groups_active,
                {file_a: {'g': False, 'h': True}, file_b: {'g': True}},
            )
        self.assertEqual(
            self.request(self.client.get_groups),
            {file_a: {'g': True}, file_b: {'g': False}},
            'none changed',
        )

    def test_a_new_group_is_active_unless_a_group_of_its_name_is(self):
        file_a, file_b = self.files

        self.assertTrue(self.request(self.client.new_group, file_a, 'h'))
        self.assertFalse(self.request(self.client.new_group, file_b, 'h'))

        self.assertEqual(
            self.request(self.client.get_groups),
            {file_a: {'g': False, 'h': True}, file_b: {'g': False, 'h': False}},
        )

    def test_two_active_groups_of_one_name_are_refused(self):
        file_a, file_b = self.files
        self.request(self.client.set_groups_active, {file_a: {'g': True}})

        with self.assertRaises(ValueError):
            self.request(self.client.set_groups_active, {file_b: {'g': True}})

        self.assertEqual(
            self.request(self.client.get_groups),
            {file_a: {'g': True}, file_b: {'g': False}},
        )


class GlobalsFileCopyTests(RemoteCommandTestCase):
    """A globals file built remotely from nothing stands in for the one it copies."""

    GROUPS = {
        'one': {
            'a': {'default': '1', 'units': 'MHz'},
            'b': {'default': 'a', 'scan': '[a, 2]', 'scan_enabled': True, 'expansion': 'pair'},
        },
        'two': {
            'c': {'default': '0', 'scan': '[3, 4]', 'scan_enabled': True, 'expansion': 'pair'},
            'd': {'default': '0', 'scan': '[5, 6]', 'scan_enabled': True},
            # As upstream runmanager leaves a boolean:
            'e': {'default': 'True', 'units': 'Bool', 'jit_enabled': True},
        },
    }

    def make_app(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.original = os.path.join(self.directory, 'original.toml')
        globals_file.new_globals_file(self.original)
        for group_name, records in self.GROUPS.items():
            runmanager.new_group(self.original, group_name)
            runmanager.new_globals(self.original, group_name, records)
        return groups_window([self.original])

    def read_globals(self):
        """Everything a shot is made from, as a remote caller reads it."""
        return {
            'globals': self.request(self.client.get_globals),
            'values': self.request(self.client.get_values, raw=True),
            'scans': self.request(self.client.get_scans, raw=True),
            'units': self.request(self.client.get_units),
            'scan_enabled': self.request(self.client.get_scan_enabled),
            'jit_enabled': self.request(self.client.get_jit_enabled),
            'expansions': self.request(self.client.get_expansions),
            'n_shots': self.request(self.client.n_shots),
            'error_in_globals': self.request(self.client.error_in_globals),
        }

    def test_a_copy_built_remotely_is_used_in_place_of_the_original(self):
        original = self.original
        self.request(self.client.set_groups_active, {original: {'one': True, 'two': True}})
        before = self.read_globals()
        self.assertEqual(before['n_shots'], 4)
        self.assertFalse(before['error_in_globals'])

        copy = self.request(
            self.client.new_globals_file, os.path.join(self.directory, 'copy.toml')
        )
        for group_name, names in self.GROUPS.items():
            self.assertFalse(
                self.request(self.client.new_group, copy, group_name),
                'an active group has its name, so it is left inactive',
            )
            fields = {
                name: {
                    'value': before['values'][name],
                    'units': before['units'][name],
                    'scan': before['scans'][name],
                    'scan_enabled': before['scan_enabled'][name],
                    'jit_enabled': before['jit_enabled'][name],
                    'expansion': before['expansions'][name],
                }
                for name in names
            }
            self.request(self.client.new_globals, copy, group_name, fields)
        self.request(
            self.client.set_groups_active,
            {
                original: {'one': False, 'two': False},
                copy: {'one': True, 'two': True},
            },
        )
        self.request(self.client.close_globals_file, original)

        self.assertEqual(self.read_globals(), before)
        self.assertEqual(list(self.request(self.client.get_groups)), [copy])
        with self.assertRaises(FileExistsError):
            self.request(self.client.new_globals_file, original)


class PreparsingApp(FakeApp):
    """The application's preparse thread, over a globals file that is not there."""

    preparse_globals_loop = RunManager.preparse_globals_loop
    wait_until_preparse_complete = RunManager.wait_until_preparse_complete
    preparse_globals = RunManager.preparse_globals
    parse_globals = RunManager.parse_globals

    def __init__(self, directory):
        super().__init__()
        self.preparse_globals_required = queue.Queue()
        self.n_shots = 3
        self.missing_globals_file = os.path.join(directory, 'moved.toml')

    def get_active_groups(self, interactive=True):
        return {'group': self.missing_globals_file}


class PreparseFailureTests(RemoteCommandTestCase):
    def make_app(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        return PreparsingApp(directory)

    def test_a_command_waiting_on_a_preparse_is_answered_after_one_fails(self):
        # BLACS is answered on the thread such a command waits on, so a wait
        # that never ends leaves BLACS unanswered too.
        reported = threading.Event()
        # A command the preparse never released holds the server's shutdown, so
        # it is released first (cleanups run in reverse) and a regression
        # fails on the client's timeout instead of hanging:
        waiting = self.app.preparse_globals_required

        def release_waiters():
            while waiting.unfinished_tasks:
                waiting.task_done()

        self.addCleanup(release_waiters)
        with mock.patch.object(main_module, 'qtlock', threading.Lock()), mock.patch.object(
            main_module, 'raise_exception_in_thread', lambda exc_info: reported.set()
        ):
            threading.Thread(target=self.app.preparse_globals_loop, daemon=True).start()
            waiting.put(None)

            answer = self.request(self.client.n_shots)

            self.assertTrue(reported.wait(5), 'the failed preparse is still reported')
        self.assertEqual(answer, 3)


if __name__ == '__main__':
    unittest.main()
