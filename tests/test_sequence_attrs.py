#####################################################################
#                                                                   #
# /tests/test_sequence_attrs.py                                     #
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
"""The sequence a default shot belongs to."""
import datetime
import os
import shutil
import tempfile
import threading
import types
import unittest
from unittest import mock

# h5_lock must be imported before h5py is, by anything in the process, and it
# is what runmanager imports h5py through. Naming it here rather than relying
# on runmanager below, so that this file can be run on its own.
import labscript_utils.h5_lock  # noqa: F401
import h5py
import runmanager
import runmanager.globals_file as globals_file
from fixtures import DATASET_NAMING, RunManager, labconfig
from runmanager.queueing import QueueController, QueueManager


class DefaultSequenceTests(unittest.TestCase):
    """All of a day's default shots are one sequence, claiming no index."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.labscript_file = os.path.join(self.directory, 'experiment.py')
        self.globals_file = os.path.join(self.directory, 'globals.toml')
        globals_file.new_globals_file(self.globals_file)
        runmanager.new_group(self.globals_file, 'group')

    def at(self, hour):
        """Runmanager's clock, reading this hour of 23 September 2026."""
        clock = types.SimpleNamespace(
            now=lambda: datetime.datetime(2026, 9, 23, hour, 1, 2)
        )
        return mock.patch.object(
            runmanager.compiler, 'datetime', types.SimpleNamespace(datetime=clock)
        )

    def test_every_default_shot_of_a_day_is_in_one_sequence(self):
        with self.at(8):
            morning, _, _ = runmanager.new_sequence_details(
                self.labscript_file, config=labconfig(self.directory), default=True
            )
        with self.at(21):
            evening, _, _ = runmanager.new_sequence_details(
                self.labscript_file, config=labconfig(self.directory), default=True
            )

        self.assertEqual(morning['sequence_id'], evening['sequence_id'])
        self.assertEqual(morning['sequence_index'], -1)
        next_index = runmanager.next_sequence_index(
            os.path.join(self.directory, 'experiment'),
            datetime.datetime(2026, 9, 23),
            increment=False,
        )
        self.assertEqual(next_index, 0, 'and no sequence index was claimed')

    def test_idle_default_uses_standard_with_a_dataset_profile_selected(self):
        app = self.default_shot_app(naming_profiles={'Dataset': DATASET_NAMING})
        app.shot_naming_profile = 'Dataset'
        app.shot_naming_batch_index = 7
        shot = self.default_shot(app)
        self.assertEqual(shot['sequence_attrs']['sequence_index'], -1)
        self.assertEqual(
            os.path.dirname(shot['path']),
            os.path.join(self.directory, 'experiment', '2026', '09', '23', 'default'),
        )
        self.assertFalse(os.path.exists(os.path.join(self.directory, 'experiment', '2026', '09', '23', 'Batch_07')))

    def default_shot(self, app, hour=8):
        """The queue row of one default shot this app produces at this hour."""
        app._default_shot_ready = None
        app._default_shot_preparing = True
        with self.at(hour):
            app.prepare_default_shot(self.labscript_file, app._default_shot_generation)
        self.assertIsNotNone(app._default_shot_ready, app.said)
        return app._default_shot_ready

    def default_shot_app(self, **runmanager_settings):
        """A runmanager just started, over the globals file in the directory."""
        app = RunManager.__new__(RunManager)
        app.exp_config = labconfig(self.directory, **runmanager_settings)
        app.sequences = {}
        app.said = []
        app._default_shot_lock = threading.RLock()
        app._default_shot_generation = 0
        app.ui = types.SimpleNamespace(
            checkBox_view_shots=types.SimpleNamespace(isChecked=lambda: False)
        )
        app.get_active_groups = lambda interactive=True: {'group': self.globals_file}
        app.output_box = types.SimpleNamespace(
            output=lambda text, red=False: app.said.append(text)
        )
        app.queue_controller = QueueController()
        app.queue_manager = QueueManager(
            app.queue_controller,
            app.prepare_queue_shot,
            lambda labscript_file, run_file: (True, ''),
            lambda run_file: None,
            app.output_box.output,
        )
        self.addCleanup(app.queue_manager.shutdown)
        return app

    def test_closing_runmanager_deletes_a_default_shot_not_handed_over(self):
        app = self.default_shot_app()
        row = self.default_shot(app)
        # What the window starts and closing shuts down, which a test does not start:
        app.offer_to_save_changes = lambda *args, **kwargs: True
        for name in ('analysis_submission', 'blacs_link', 'runviewer_link'):
            setattr(app, name, types.SimpleNamespace(shutdown=lambda: None))
        app.to_child = types.SimpleNamespace(put=lambda message: None)
        app.output_box.shutdown = lambda: None

        self.assertTrue(app.on_close_event())

        self.assertFalse(os.path.exists(row['path']))

    def test_a_default_shot_keeps_the_digits_its_script_name_ends_in(self):
        self.labscript_file = os.path.join(self.directory, 'scan_2.py')
        open(self.labscript_file, 'w').close()

        row = self.default_shot(self.default_shot_app())

        self.assertTrue(row['path'].endswith('_scan_2_0.h5'), row['path'])

    def test_default_shots_named_by_a_global_are_numbered_through_a_restart(self):
        # Named after a global, the day's default files differ in more than
        # their number, and a restart forgets the count; the run number is
        # still the one sequence's, and the queue row carries it.
        runmanager.new_global(self.globals_file, 'group', 'x')
        prefix = '{globals[x]}_{script_basename}'
        rows = []
        app = self.default_shot_app(filename_prefix_format=prefix)
        for x, restart in (('1', False), ('2', False), ('1', True)):
            globals_file.set_field(self.globals_file, 'group', 'x', 'default', x)
            if restart:
                app = self.default_shot_app(filename_prefix_format=prefix)
            rows.append(self.default_shot(app))

        self.assertEqual([row['run_no'] for row in rows], [0, 1, 2])
        for row in rows:
            with h5py.File(row['path'], 'r') as shot:
                self.assertEqual(row['run_no'], shot.attrs['run number'])
                self.assertEqual(
                    shot.attrs['sequence_id'], row['sequence_attrs']['sequence_id']
                )
                self.assertEqual(shot.attrs['sequence_index'], -1)

    def test_a_default_shot_recovers_a_run_number_before_the_script_name(self):
        prefix = '{{batch}}_Shot_{run_number:02d}_{script_basename}_{{run_number}}'
        self.default_shot(self.default_shot_app(filename_prefix_format=prefix))
        restarted = self.default_shot(self.default_shot_app(filename_prefix_format=prefix))
        self.assertEqual(
            os.path.basename(restarted['path']), '{batch}_Shot_01_experiment_{run_number}.h5'
        )


class RunFilesTests(unittest.TestCase):
    def test_a_filename_global_lookup_can_use_a_key_with_a_slash(self):
        [path] = runmanager.make_run_files(
            '.', None, [{'labels': {'a/b': 'experiment_{run_number}'}}], {},
            '{globals[labels]["a/b"]}', create_files=False,
        )
        self.assertEqual(os.path.basename(path), 'experiment_{run_number}_0.h5')

    def test_a_filename_with_an_explicit_number_refuses_per_shot_fields(self):
        files = runmanager.make_run_files(
            '.', None, [{'tag': '1'}], {}, '{globals[tag]}{run_number:02d}',
            create_files=False,
        )
        with self.assertRaisesRegex(ValueError, 'path shared by the sequence'):
            next(files)

    def test_the_output_parent_cannot_leave_the_script_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            config = labconfig(directory, output_parent_format='../Batch_00')
            with self.assertRaisesRegex(ValueError, 'inside the script'):
                runmanager.new_sequence_details('experiment.py', config=config)
            self.assertEqual(os.listdir(directory), ['labconfig.toml'])

    def test_n_runs_reaches_past_a_number_taken_by_a_file_already_there(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        open(os.path.join(directory, 'test_0.h5'), 'w').close()

        [path] = runmanager.make_run_files(directory, None, [{}], {}, 'test')

        self.assertEqual(os.path.basename(path), 'test_1.h5')
        with h5py.File(path, 'r') as shot:
            self.assertEqual((shot.attrs['run number'], shot.attrs['n_runs']), (1, 2))
