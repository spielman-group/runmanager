#####################################################################
#                                                                   #
# /tests/test_configuration.py                                      #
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
"""The shots waiting in the queue, in a saved configuration."""
import os
import queue
import tempfile
import threading
import types
import unittest
from pathlib import Path
from tomllib import TOMLDecodeError
from unittest import mock

from labscript_utils.labconfig import load_appconfig, save_appconfig
from qtutils.qt.QtCore import Qt
from qtutils.qt.QtGui import QStandardItemModel
from qtutils.qt.QtWidgets import QApplication, QMessageBox
import runmanager
import runmanager.globals_file as globals_file

# fixtures stubs the splash and does the guarded import of the application.
from fixtures import DATASET_NAMING, RunManager, labconfig, load_main_ui
from runmanager.queueing import (
    COMPILE_MODE_LAZY,
    EMPTY_QUEUE_DEFAULT_LABSCRIPT,
    QueueController,
    QueueManager,
)

_qapplication = None


class QueueInConfigurationTests(unittest.TestCase):
    def setUp(self):
        global _qapplication
        if QApplication.instance() is None:
            # Held for the life of the process: a QApplication that is garbage
            # collected takes every widget built under it down with it.
            _qapplication = QApplication([])
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def session(self, *shots):
        """Runmanager without its startup, with these shots in its queue."""
        app = RunManager.__new__(RunManager)
        app.ui = load_main_ui()
        app.init_config_window_title()
        app.groups_model = QStandardItemModel()
        app.axes_model = QStandardItemModel()
        app.currently_open_groups = {}
        app.analysis_submission = types.SimpleNamespace(
            get_save_data=dict, restore_save_data=lambda data: None
        )
        app.queue_controller = QueueController()
        app._default_shot_lock = threading.RLock()
        app._default_shot_generation = 0
        app._default_shot_ready = None
        app.queue_manager = QueueManager(
            app.queue_controller,
            lambda item, default_globals: None,
            lambda labscript_file, path: (True, ''),
            lambda path: None,
            lambda *args, **kwargs: None,
        )
        self.addCleanup(app.queue_manager.shutdown)
        app.setup_queue_tab()
        app.queue_empty_policy_combo.currentIndexChanged.connect(app.on_queue_empty_policy_changed)
        app.queue_compile_mode_combo.currentIndexChanged.connect(app.on_queue_compile_mode_changed)
        app.ui.lineEdit_default_labscript_file.textChanged.connect(
            app.on_default_labscript_file_text_changed
        )
        app.queue_manager.enqueue([
            shot if isinstance(shot, dict) else {'path': shot, 'compiled': True}
            for shot in shots
        ])
        return app

    def test_queued_shots_return_only_at_startup_but_queue_settings_load_every_time(self):
        a, b, c = (os.path.join(self.directory, f'{name}.h5') for name in 'abc')
        path = os.path.join(self.directory, 'runmanager.toml')
        closing = self.session(a, b)
        closing.queue_manager.set_paused(True)
        script = os.path.join(self.directory, 'default.py')
        closing.ui.lineEdit_default_labscript_file.setText(script)
        combo = closing.queue_empty_policy_combo
        combo.setCurrentIndex(combo.findData(EMPTY_QUEUE_DEFAULT_LABSCRIPT))
        combo = closing.queue_compile_mode_combo
        combo.setCurrentIndex(combo.findData(COMPILE_MODE_LAZY))
        closing.save_configuration(path)

        starting = self.session()
        starting.load_configuration(path, at_startup=True)
        self.assertEqual(starting.queue_controller.get_queue_paths(), [a, b])
        self.assertEqual(starting.queue_compile_mode_combo.currentData(), COMPILE_MODE_LAZY)

        running = self.session(c)
        running.load_configuration(path)
        self.assertEqual(running.queue_controller.get_queue_paths(), [c])
        state = running.queue_controller.get_queue_state()
        self.assertTrue(state['paused'])
        self.assertEqual(state['default_labscript_file'], script)
        self.assertEqual(running.ui.lineEdit_default_labscript_file.text(), script)
        self.assertEqual(state['empty_queue_policy'], EMPTY_QUEUE_DEFAULT_LABSCRIPT)
        self.assertEqual(running.queue_empty_policy_combo.currentData(), state['empty_queue_policy'])
        self.assertEqual(state['compile_mode'], COMPILE_MODE_LAZY)
        self.assertEqual(running.queue_compile_mode_combo.currentData(), COMPILE_MODE_LAZY)

    def test_startup_restores_path_only_queue_rows_and_the_saved_controls(self):
        shot = os.path.join(self.directory, 'legacy.h5')
        config = save_appconfig(os.path.join(self.directory, 'runmanager.toml'), {
            'runmanager_state': {
                'queue_state': {'items': [shot], 'paused': True, 'compile_mode': COMPILE_MODE_LAZY},
            },
        })
        app = self.session()
        app.load_configuration(config, at_startup=True)

        self.assertEqual(app.queue_controller.get_queue_paths(), [shot])
        self.assertTrue(app.queue_pause_button.isChecked())
        self.assertEqual(app.queue_compile_mode_combo.currentData(), COMPILE_MODE_LAZY)

    def test_a_failed_configuration_read_leaves_open_and_active_globals_in_place(self):
        globals_path = os.path.join(self.directory, 'globals.toml')
        globals_file.new_globals_file(globals_path)
        runmanager.new_group(globals_path, 'active')
        app = self.session()
        app.preparse_globals_required = queue.Queue()
        app.setup_groups_tab()
        app.open_globals_file(globals_path)
        active = app.get_group_item_by_name(globals_path, 'active', app.GROUPS_COL_ACTIVE)
        active.setCheckState(Qt.CheckState.Checked)
        corrupt = Path(self.directory, 'interrupted.toml')
        corrupt.write_text('[runmanager_state\n', encoding='utf-8')

        with self.assertRaises(TOMLDecodeError):
            app.load_configuration(corrupt)

        self.assertEqual(app.get_active_groups(interactive=False), {'active': globals_path})

    def test_quitting_after_incomplete_globals_restore_does_not_silently_save(self):
        missing = os.path.join(self.directory, 'unavailable.toml')
        selection = {'h5_files_open': [missing], 'active_groups': [[missing, 'controls']]}
        config = save_appconfig(os.path.join(self.directory, 'runmanager.toml'), {
            'runmanager_state': selection,
        })
        app = self.session()
        app.output_box = types.SimpleNamespace(output=lambda *args, **kwargs: None)
        app.load_configuration(config, at_startup=True)
        app.ui.resize(app.ui.width() + 80, app.ui.height() + 80)

        with mock.patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            self.assertTrue(app.offer_to_save_changes('Quit runmanager', quitting=True))

        self.assertEqual(load_appconfig(config)['runmanager_state'], selection)

    def test_quitting_after_loading_settings_preserves_the_different_saved_queue(self):
        a, b, c = (os.path.join(self.directory, f'{name}.h5') for name in 'abc')
        config = os.path.join(self.directory, 'runmanager.toml')
        parked = self.session(a, b)
        parked.queue_manager.set_paused(True)
        parked.save_configuration(config)
        saved = load_appconfig(config)['runmanager_state']['queue_state']

        running = self.session(c)
        running.load_configuration(config)
        self.assertEqual(running.queue_controller.get_queue_paths(), [c])
        running.ui.resize(running.ui.width() + 80, running.ui.height() + 80)
        with mock.patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            self.assertTrue(running.offer_to_save_changes('Quit runmanager', quitting=True))

        self.assertEqual(load_appconfig(config)['runmanager_state']['queue_state'], saved)

    def test_profile_and_batch_restore_together_with_original_queue_naming(self):
        script = Path(self.directory, 'experiment.py')
        script.touch()
        parent = Path(self.directory, 'experiment', '2026', '04', '21', 'Batch_02')
        prefix = os.path.join('Set_0000', 'Dataset_Shot_{run_number:02d}_experiment')
        shot = {
            'path': str(parent / 'Set_0000' / 'Dataset_Shot_00_experiment.h5'),
            'compiled': True,
            'run_no': 0,
            'sequence_attrs': {
                'script_basename': 'experiment',
                'sequence_index': 0,
                'sequence_id': 'older-sequence',
                'shot_naming_profile': 'Dataset',
                'batch_index': 2,
            },
            'name_format': (str(parent), prefix),
        }

        def configure_naming(app):
            app.exp_config = labconfig(self.directory, naming_profiles={'Dataset': DATASET_NAMING})
            app.output_box = types.SimpleNamespace(output=lambda *args, **kwargs: None)
            app.previous_default_output_folder = ''
            app.n_shots = 5
            app.sequences = {}
            app.setup_shot_naming()
            app.ui.combo_shot_naming.currentTextChanged.connect(app.on_shot_naming_changed)
            app.ui.spin_naming_batch.valueChanged.connect(app.on_shot_naming_changed)
            app.ui.lineEdit_labscript_file.textChanged.connect(app.on_labscript_file_text_changed)
            app.ui.lineEdit_shot_output_folder.textChanged.connect(app.on_shot_output_folder_text_changed)

        closing = self.session(shot)
        configure_naming(closing)
        closing.ui.lineEdit_labscript_file.setText(str(script))
        closing.ui.combo_shot_naming.setCurrentText('dataset')
        closing.ui.spin_naming_batch.setValue(7)
        path = os.path.join(self.directory, 'runmanager.toml')
        closing.save_configuration(path)

        closing.load_configuration(path)
        closing.ui.resize(closing.ui.width() + 80, closing.ui.height() + 80)
        with mock.patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as prompt:
            self.assertTrue(closing.offer_to_save_changes('Quit runmanager', quitting=True))
        prompt.assert_not_called()

        starting = self.session()
        configure_naming(starting)
        starting.load_configuration(path, at_startup=True)
        self.assertEqual(starting.resolve_shot_naming(), ('dataset', 7))
        self.assertEqual(starting.ui.spin_naming_batch.value(), 7)
        self.assertIn(os.path.join('Batch_07', 'Set_0000'), starting.preview_shot_naming())
        self.assertEqual(starting.queue_controller.get_queue_paths(), [shot['path']])
        restored = starting.sequences[('older-sequence', 0)]
        self.assertEqual(restored[:3], (shot['path'], shot['sequence_attrs'], 1))
        self.assertEqual(tuple(restored[3]), shot['name_format'])
        [appended] = starting.reindex_run_file_infos(
            [{'shot_globals': {}}], restored[0], index_start=restored[2], name_format=restored[3]
        )
        self.assertEqual(appended['path'], shot['path'].replace('_Shot_00_', '_Shot_01_'))
