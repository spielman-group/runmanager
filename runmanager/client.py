DEFAULT_PORT = 42523

from labscript_utils.ls_zprocess import ZMQClient

# What queue_exchange tells BLACS: a shot to run (the only answer with a path), a
# paused queue, a next shot still compiling, or nothing. BLACS can then say why no
# queued work is arriving, or wait for it; neither is a reason for it to stop:
PROVIDER_SHOT = 'shot'
PROVIDER_PAUSED = 'paused'
PROVIDER_PENDING = 'pending'
PROVIDER_NONE = 'none'
# How Engage adds its batch to the queue: as a sequence of its own or to the
# last one, with the queue emptied first or not. See engage():
SUBMISSION_MODE_NEW_SEQUENCE = 'new_sequence'
SUBMISSION_MODE_PREPEND = 'prepend'
SUBMISSION_MODE_LAST_SEQUENCE = 'last_sequence'
SUBMISSION_MODE_NEW_SEQUENCE_CLEAR_QUEUE = 'new_sequence_clear_queue'
SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE = 'last_sequence_clear_queue'
# The values of each step in a shot's record. See shot_status():
COMPILE_WAITING = 'waiting'
COMPILE_COMPILING = 'compiling'
COMPILE_COMPILED = 'compiled'
COMPILE_FAILED = 'failed'
QUEUE_QUEUED = 'queued'
QUEUE_BLOCKED = 'blocked'
QUEUE_LEFT = 'left'
QUEUE_NOT_QUEUED = 'not queued'
BLACS_WAITING = 'waiting'
BLACS_RUNNING = 'running'
BLACS_COMPLETED = 'completed'
BLACS_ABORTED = 'aborted'
BLACS_FAILED = 'failed'
BLACS_REJECTED = 'rejected'
BLACS_CANCELLED = 'cancelled'
LYSE_WAITING = 'waiting'
LYSE_SENT = 'sent'
LYSE_REJECTED = 'rejected'
LYSE_NOT_SENT = 'not sent'
# How BLACS may say a shot it was offered turned out. Every one but 'completed'
# leaves the row at the head of the queue in red; see shot_finished() in
# queueing.py:
SHOT_OUTCOME_STATUSES = (BLACS_COMPLETED, BLACS_ABORTED, BLACS_FAILED, BLACS_REJECTED)


def bound_for_lyse(record):
    """Whether a :meth:`RunmanagerClient.shot_status` record's shot has gone to
    lyse, or is still to go once BLACS completes it."""
    return record['lyse'] in (LYSE_WAITING, LYSE_SENT)


class SequenceRefused(ValueError):
    """Runmanager will not add shots to the sequence asked for."""


class RunmanagerClient(ZMQClient):
    """A ZMQClient for communication with runmanager"""

    server = 'runmanager'
    default_port = DEFAULT_PORT

    def get_version(self):
        """Return the version of runmanager the server is running in"""
        return self.request('get_version')

    def get_values(self, raw=False):
        """Return all active globals' Default values.

        If raw=True, return the stored Default expression strings. Otherwise return
        the evaluated Python values."""
        return self.request('get_values', raw=raw)

    def get_globals(self, raw=False):
        """Return all active globals' effective values.

        If raw=True, return the stored effective expression strings. Otherwise return
        the evaluated Python values."""
        return self.request('get_globals', raw=raw)

    def set_values(self, globals, raw=False, skip_missing=False, preserve_comments=True):
        """Set Default expressions for active globals.

        Unless ``raw``, a comment the stored expression ends with is kept on the
        new one, if ``preserve_comments``. A raw expression is stored as given.

        Parameters
        ----------
        globals : dict
            ``{global_name: value}``. Nothing is written if any is refused.
        raw : bool
            If True, each value is a string, the expression to store. Otherwise
            the ``repr`` of each value is stored.
        skip_missing : bool
            If True, a name in no active group is skipped and the others are
            written. Otherwise it is refused.
        preserve_comments : bool
            If False, the stored comment is not kept.

        Returns
        -------
        list of str
            The names skipped for being in no active group, in the order
            given. Always empty unless ``skip_missing`` is True.

        Raises
        ------
        ValueError
            For a name in no active group while ``skip_missing`` is False, or
            one in a legacy HDF5 globals file.
        TypeError
            For a value that is not a string while ``raw`` is True.
        RuntimeError
            For a name defined in more than one active group.
        """
        # Sent only when False, so that the default call works with a server that
        # does not take it:
        kwargs = {} if preserve_comments else {'preserve_comments': False}
        return self.request(
            'set_values', globals, raw=raw, skip_missing=skip_missing, **kwargs
        )

    def get_scans(self, raw=False):
        """Return all active globals' Scan values.

        If raw=True, return the stored Scan expression strings. Otherwise return the
        evaluated Python values."""
        return self.request('get_scans', raw=raw)

    def set_scans(self, globals, raw=False, skip_missing=False, preserve_comments=True):
        """Set Scan expressions for active globals.

        Parameters
        ----------
        globals : dict
            ``{global_name: value}``, as for ``set_values``.
        raw : bool
            As for ``set_values``.
        skip_missing : bool
            As for ``set_values``.
        preserve_comments : bool
            As for ``set_values``.

        Returns
        -------
        list of str
            The names skipped for being in no active group, as ``set_values``
            returns them.

        Raises
        ------
        ValueError, TypeError, RuntimeError
            As ``set_values`` raises them.
        """
        kwargs = {} if preserve_comments else {'preserve_comments': False}
        return self.request(
            'set_scans', globals, raw=raw, skip_missing=skip_missing, **kwargs
        )

    def get_scan_enabled(self):
        """Return all active globals' Scan? state."""
        return self.request('get_scan_enabled')

    def set_scan_enabled(self, globals):
        """Set Scan? state for active globals."""
        return self.request('set_scan_enabled', globals)

    def get_jit_enabled(self):
        """Return all active globals' JIT? state."""
        return self.request('get_jit_enabled')

    def set_jit_enabled(self, globals):
        """Set JIT? state for active globals."""
        return self.request('set_jit_enabled', globals)

    def get_expansions(self):
        """Return all active globals' expansion modes.

        Waits for the preparse first, because it guesses the expansion of a
        global whose type has changed.

        Returns
        -------
        dict
            ``{global_name: expansion}``, where expansion is ``''`` for none,
            ``'outer'`` or the name of a zip group. A global with Scan? ticked
            always has one.
        """
        return self.request('get_expansions')

    def set_expansions(self, globals, skip_missing=False):
        """Set the expansion mode of active globals.

        Parameters
        ----------
        globals : dict
            ``{global_name: expansion}``, each a string: ``''`` for none,
            ``'outer'`` or the name of a zip group. A global with Scan? ticked
            always has an expansion, so ``''`` is stored for it as ``'outer'``.
            Nothing is written if any is refused.
        skip_missing : bool
            If True, a name in no active group is skipped and the others are
            written. Otherwise it is refused.

        Returns
        -------
        list of str
            The names skipped for being in no active group, as ``set_values``
            returns them.

        Raises
        ------
        ValueError
            For a name in no active group while ``skip_missing`` is False, or
            one in a legacy HDF5 globals file.
        TypeError
            For an expansion that is not a string.
        RuntimeError
            For a name defined in more than one active group.
        """
        return self.request('set_expansions', globals, skip_missing=skip_missing)

    def get_units(self):
        """Return all active globals' units.

        Returns
        -------
        dict
            ``{global_name: units}``, the text of each global's Units column.
        """
        return self.request('get_units')

    def get_groups(self):
        """Return which groups of the open globals files are active.

        Returns
        -------
        dict
            ``{globals_file: {group_name: active}}`` for every open globals
            file, with ``active`` a bool. The same group name in two files stays
            distinct.
        """
        return self.request('get_groups')

    def set_groups_active(self, groups):
        """Activate or deactivate groups of the open globals files.

        Does what ticking each group's Active box does, so the globals are
        parsed again. Groups not named are left as they are.

        Parameters
        ----------
        groups : dict
            ``{globals_file: {group_name: active}}``, as ``get_groups`` returns
            it, with ``active`` a bool. Nothing is changed if any is refused.

        Raises
        ------
        ValueError
            For a group that is not in an open globals file.
        TypeError
            For an ``active`` that is not a bool.
        """
        return self.request('set_groups_active', groups)

    def new_globals_file(self, path):
        """Create an empty TOML globals file and open it, as New globals file does.

        Parameters
        ----------
        path : str
            Path of the new file, ending in ``.toml``. A relative path is taken
            from runmanager's working directory.

        Returns
        -------
        str
            The absolute path of the file, as ``get_groups`` names it.

        Raises
        ------
        FileExistsError
            For a path that exists.
        runmanager.globals_file.GlobalsFileError
            For a path not ending in ``.toml``.
        """
        return self.request('new_globals_file', path)

    def open_globals_file(self, path):
        """Open a globals file, with none of its groups active.

        Opening one already open changes nothing. A legacy HDF5 globals file
        can be opened and read, but not written remotely.

        Returns
        -------
        str
            The absolute path of the file, as ``get_groups`` names it.

        Raises
        ------
        FileNotFoundError
            For a path that is not a file.
        """
        return self.request('open_globals_file', path)

    def close_globals_file(self, path):
        """Close an open globals file, and the tabs of its groups, with no confirmation.

        Its groups stop being active.

        Raises
        ------
        ValueError
            For a file that is not open, by the path ``get_groups`` gives.
        """
        return self.request('close_globals_file', path)

    def new_group(self, globals_file, group_name):
        """Add a group to an open globals file, as its click-to-add row does.

        The group's tab is opened. The group is made active, as in the window,
        unless a group of the same name is already active, when it is left
        inactive: two active groups may not share a name.

        Parameters
        ----------
        globals_file : str
            A TOML globals file, open, by the path ``get_groups`` gives.
        group_name : str
            The new group's name.

        Returns
        -------
        bool
            Whether the new group is active.

        Raises
        ------
        ValueError
            For a file that is not open, a legacy HDF5 globals file, or a name
            that is not a valid group name.
        RuntimeError
            When two active groups already share a name.
        runmanager.globals_file.GlobalsFileError
            For a name the file already has.
        """
        return self.request('new_group', globals_file, group_name)

    def new_globals(self, globals_file, group_name, globals):
        """Add globals to a group: all of them, or none if any is refused.

        Only a TOML globals file is written; convert a legacy HDF5 one in the
        window first. If the group is open in a tab, the globals show there.

        Parameters
        ----------
        globals_file : str
            Path of the globals file, as ``get_groups`` returns it. It need not
            be open.
        group_name : str
            A group in that file.
        globals : dict
            ``{global_name: fields}``, each name a valid Python variable name
            and each ``fields`` a dict of any of ``value``, ``units``, ``scan``
            and ``expansion``, as strings, and ``scan_enabled`` and
            ``jit_enabled``, as bools. A field left out is empty or False.

        Returns
        -------
        dict
            ``{global_name: fields}``, with every field, as the globals file
            now holds it. A global with Scan? ticked and no expansion holds
            ``'outer'``.

        Raises
        ------
        ValueError
            For a legacy HDF5 globals file, a name that is not a valid Python
            variable name, a field not listed above, or both Scan? and JIT?
            ticked.
        TypeError
            For a field of the wrong type.
        runmanager.globals_file.GlobalsFileError
            For a name the group already has, or a group the file lacks.
        FileNotFoundError
            For a globals file that does not exist.
        """
        return self.request('new_globals', globals_file, group_name, globals)

    def delete_global(self, global_name):
        """Delete an active global from its group, with no confirmation.

        Parameters
        ----------
        global_name : str
            A global of an active group.

        Returns
        -------
        str
            The name deleted.

        Raises
        ------
        ValueError
            For a name in no active group, or one in a legacy HDF5 globals file.
        RuntimeError
            For a name defined in more than one active group.
        """
        return self.request('delete_global', global_name)

    def engage(
        self,
        submission_mode=SUBMISSION_MODE_NEW_SEQUENCE,
        sequence_id=None,
        sequence_index=None,
        dry_run=False,
        *,
        naming_profile=None,
        batch_index=None,
    ):
        """Compile the shots the window's globals expand into, and queue them.

        Does what the window's Engage button does with its globals, scans and
        shuffle as they stand, sending the shots where its BLACS and runviewer
        checkboxes say; ``n_shots`` says how many there will be. Answers once
        the batch is made, before its shots compile, so each ``path`` is where
        a file will be written and not a file that is there yet. With 'BLACS'
        unticked the shots are not queued, so ``get_queue`` does not list them,
        and ``shot_status`` gives each a ``queue`` of ``'not queued'``, with a
        compile error as its ``message``. Nor are they a sequence: they claim
        no sequence index, no later batch can join them, and their files are
        written not to the shot output folder but to a temporary folder that
        runmanager removes when it exits. ``test_compile`` is how to check
        that a script compiles.

        Parameters
        ----------
        submission_mode : str
            How the batch joins the queue, one of the ``SUBMISSION_MODE_``
            constants of this module, each named after an entry of the window's
            Engage menu:

            ``SUBMISSION_MODE_NEW_SEQUENCE``
                "Add shots to new sequence": the batch is a sequence of its own.
            ``SUBMISSION_MODE_PREPEND``
                Prepend a new sequence before all waiting shots, after any
                shot already with BLACS. Uses Standard naming unless a
                profile is given. Cannot join an existing sequence.
            ``SUBMISSION_MODE_LAST_SEQUENCE``
                "Add shots to last sequence": the batch is added to the sequence
                of the last shot queued or, with none queued, of the shot last
                sent to BLACS, and is a sequence of its own if there is neither.
            ``SUBMISSION_MODE_NEW_SEQUENCE_CLEAR_QUEUE``
                "Empty queue, then add shots to new sequence": the queued shots
                not yet sent to BLACS are deleted first. Running, failed,
                rejected and cancelled rows are kept.
            ``SUBMISSION_MODE_LAST_SEQUENCE_CLEAR_QUEUE``
                "Empty queue, then add shots to last sequence": the queue is
                emptied in the same way, and the batch is added to the sequence
                of the shot last sent to BLACS or, if none has been sent, of the
                last shot queued, and is a sequence of its own if there is
                neither.
        sequence_id : str, optional
            The ``sequence_id`` of an earlier sequence the batch joins, in place
            of the one ``submission_mode`` finds, as ``submit_shots`` takes it,
            and numbered after every shot of it runmanager has made.
        sequence_index : int, optional
            That sequence's ``sequence_index``, which tells apart two sequences
            started in the same second.
        dry_run : bool
            If True, compile every shot without running it, as with 'BLACS'
            unticked whatever the box says: the shots are not queued and use no
            sequence index, and each compiles only while no queued shot is
            waiting to. ``shot_status`` gives each one's result.
        naming_profile : str, optional
            Use this profile's computed output folder and filenames for a new
            sequence. The window's selection is unchanged.
        batch_index : int, optional
            Batch number for a new sequence using a profile with a batch field.
            Defaults to the window's current batch number.

        Returns
        -------
        list of dict
            One descriptor per shot, in the order made:
            ``{'shot_id', 'sequence_id', 'sequence_index', 'run_number',
            'path'}``, as ``submit_shots`` returns.

        Raises
        ------
        ValueError
            For a ``submission_mode`` that is not one of these, for any but the
            first, or a ``sequence_id``, in a dry run or while 'BLACS' is
            unticked, since the others are about the queue, and when there is
            no labscript file, or no output folder with 'BLACS' ticked, or the
            globals cannot be evaluated or expand into no shots.
        SequenceRefused
            For a sequence runmanager has no record of, one of another labscript
            file, or a ``sequence_id`` two sequences share with no
            ``sequence_index``.
        Exception
            Whatever else stops the batch being made.
        """
        naming = {}
        if naming_profile is not None or batch_index is not None:
            naming = dict(naming_profile=naming_profile, batch_index=batch_index)
        return self.request(
            'engage',
            submission_mode,
            sequence_id=sequence_id,
            sequence_index=sequence_index,
            dry_run=dry_run,
            **naming,
        )

    def abort(self):
        """Empty runmanager's queue, as its Empty queue button does.

        The shots not yet sent to BLACS are deleted. Running, failed, rejected
        and cancelled rows are kept."""
        return self.request('abort')

    def get_run_shots(self):
        """Get boolean state of the 'BLACS' checkbox.

        Whether shots compiled by Engage are put into the runmanager queue for
        BLACS to run."""
        return self.request('get_run_shots')

    def set_run_shots(self, value):
        """Set boolean state of the 'BLACS' checkbox.

        This decides only where newly engaged shots go. It is not the queue's
        pause, and it is not BLACS's own gate on running anything."""
        return self.request('set_run_shots', value)

    def get_view_shots(self):
        """Get boolean state of 'runviewer' checkbox"""
        return self.request('get_view_shots')

    def set_view_shots(self, value):
        """Set boolean state of 'runviewer' checkbox"""
        return self.request('set_view_shots', value)

    def get_analyse_shots(self):
        """Get boolean state of the lyse checkbox.

        Whether completed shots are sent to lyse."""
        return self.request('get_analyse_shots')

    def set_analyse_shots(self, value):
        """Set boolean state of the lyse checkbox.

        Setting it False also drops the shots still waiting to be sent, as
        unticking the checkbox does."""
        return self.request('set_analyse_shots', value)

    def get_shuffle(self):
        """Get boolean state of 'Shuffle' checkbox"""
        return self.request('get_shuffle')

    def set_shuffle(self, value):
        """Set boolean state of 'Shuffle' checkbox"""
        return self.request('set_shuffle', value)

    def n_shots(self):
        """Get the number of prospective shots from pressing 'Engage'"""
        return self.request('n_shots')

    def get_labscript_file(self):
        """Get the path of the current experiment script, or '' if none is selected"""
        return self.request('get_labscript_file')

    def set_labscript_file(self, value):
        """Set the current experiment script"""
        return self.request('set_labscript_file', value)

    def get_default_labscript_file(self) -> str:
        """Return the absolute path for default shots, or an empty string."""
        return self.request('get_default_labscript_file')

    def set_default_labscript_file(self, value: str) -> str:
        """Set the default-shot script and return its absolute path.

        The file must exist on the Runmanager host. A blank string clears the
        selection and returns an empty string.
        """
        return self.request('set_default_labscript_file', value)

    def get_empty_queue_policy(self) -> str:
        """Return ``'nothing'`` or ``'default_labscript'``."""
        return self.request('get_empty_queue_policy')

    def set_empty_queue_policy(self, value: str) -> str:
        """Set and return the empty-queue policy.

        Use ``'nothing'`` for Send nothing or ``'default_labscript'`` for
        Send default shot. Any other string raises ValueError.
        """
        return self.request('set_empty_queue_policy', value)

    def get_compile_mode(self) -> str:
        """Return the Queue tab's compile mode for new rows, 'eager' or 'lazy'."""
        return self.request('get_compile_mode')

    def set_compile_mode(self, value: str) -> str:
        """Set and return 'eager' or 'lazy' for newly queued shots."""
        return self.request('set_compile_mode', value)

    def get_shot_output_folder(self):
        """Get the current shot output folder"""
        return self.request('get_shot_output_folder')

    def set_shot_output_folder(self, value):
        """Set the shot output folder"""
        return self.request('set_shot_output_folder', value)

    def get_shot_naming(self):
        """Return the selected profile, batch index, profile options and next-path preview."""
        return self.request('get_shot_naming')

    def set_shot_naming(self, profile: str, batch_index: int | None = None):
        """Select the profile and computed output folder and return the next-path preview."""
        return self.request('set_shot_naming', profile, batch_index=batch_index)

    def error_in_globals(self):
        """True if any tab of an active group contains error(s)"""
        return self.request('error_in_globals')

    def is_output_folder_default(self):
        """True if the shot output folder is the default path"""
        return self.request('is_output_folder_default')

    def reset_shot_output_folder(self):
        """Reset the shot output folder to the default path"""
        return self.request('reset_shot_output_folder')

    def prepend_default_shots(self, count, values=None):
        """Queue a positive number of shots of the configured default script first.

        Use the daily default sequence (index -1), ignoring scans. Supply a
        dict of global values to override the active default expressions for
        these shots only. Include all settings changed by the optimizer.
        Returns receipts as for ``submit_shots``. These shots survive a queue
        save and restore and use the usual analysis and default cleanup settings.
        """
        return self.request('prepend_default_shots', count, values=values)

    def submit_shots(
        self, entries, sequence_id=None, sequence_index=None, *,
        naming_profile=None, batch_index=None, prepend=False,
    ):
        """Submit one shot per entry, each with the globals that entry names.

        ``entries`` is a list of ``{global_name: value}`` dicts; one entry is
        one shot, and every entry names the same globals. runmanager's window
        is normally left at the last entry. With ``prepend=True``, leave the
        window and globals unchanged and put a fresh sequence before all
        waiting shots, after any shot already with BLACS. This uses Standard
        naming unless a profile is given and cannot join an existing sequence.

        Returns one descriptor per entry, in the order submitted:
        ``{'shot_id', 'sequence_id', 'sequence_index', 'run_number', 'path'}``.
        The queue is never cleared.

        A remote session is one sequence. With no ``sequence_id`` the shots
        start a sequence of their own. Pass the ``sequence_id`` of an earlier
        submission to add to that sequence instead, numbered
        after every shot of it runmanager has made, whatever ran in between.
        Pass its ``sequence_index`` too: two sequences started in the same
        second share an id, and runmanager refuses to guess between them.
        For a new sequence, pass ``naming_profile`` and optionally ``batch_index``
        to use the profile's computed folder and filenames without changing the
        window's selection. Runmanager restores named sequences with queued
        shots. A sequence it has no record of is refused.

        Each submitted shot is written with its ``shot_id`` as a root
        attribute of its h5 file, which is where the id handed back here
        reappears: it is how a result produced from that file is matched to
        the entry that asked for it. A shot file carrying no such attribute is
        one nobody submitted -- runmanager writes the shots it makes itself,
        to keep the apparatus busy between submissions, without one.

        Raises, having submitted nothing at all, whatever it is that goes
        wrong. The whole batch is made and handed over in one go, so until
        that succeeds there is nothing queued to take back and no shot running
        under an identifier the caller was never given. A reply that times
        out is the exception: runmanager may still queue the batch, under ids
        the caller never received. A submission is answered in milliseconds,
        so a timeout means runmanager is not answering at all.

        An entry that would produce anything other than exactly one shot is
        refused this way, as a scan left on a global can make it do. So are a
        labscript file or output folder that is not set, globals that cannot
        be evaluated, entries that do not all name the same globals, a name no
        active group has, and a ``sequence_id`` runmanager has no record of, of
        another labscript file, or sharing its id with another when no
        ``sequence_index`` is given. A batch refused while its entries are
        evaluated sets no global. An append refused as it is queued leaves
        the window at its last entry. A prepend leaves globals untouched.

        An entry naming a global whose Scan? or JIT? box is ticked is refused
        too, with a ValueError that names the globals: the shot would run the
        scan, or a value read at compile time, and not the one submitted. The
        boxes are the caller's to manage, through get_scan_enabled,
        set_scan_enabled, get_jit_enabled and set_jit_enabled."""
        options = {}
        if naming_profile is not None or batch_index is not None:
            options.update(naming_profile=naming_profile, batch_index=batch_index)
        if prepend is not False:
            options['prepend'] = prepend
        return self.request(
            'submit_shots',
            list(entries),
            sequence_id=sequence_id,
            sequence_index=sequence_index,
            **options,
        )

    def shot_status(self, shot_ids):
        """Say how far each of these shots has got, step by step.

        A shot is compiled, queued, run by BLACS and, once BLACS completes it,
        analysed by lyse. Its record says where it stands in each of those
        steps. Reads only: nothing is consumed by asking, so the same ids can
        be asked about as often as wanted.

        Parameters
        ----------
        shot_ids : list of str
            The ``shot_id`` of each shot to ask about, as ``submit_shots`` and
            ``engage`` return it.

        Returns
        -------
        dict
            ``{shot_id: record}``, one entry per id asked about. ``record`` is
            ``None`` for an id runmanager has no record of, including a shot
            that left the queue before runmanager last restarted: what it
            remembers of departed shots is not saved. A shot still queued when
            the queue was saved with the front panel at shutdown is restored
            after the restart, with its BLACS and lyse progress reset:
            ``compile`` is ``'compiled'`` or ``'waiting'``, and ``blacs`` and
            ``lyse`` are ``'waiting'``. Every record that is not ``None``,
            restored ones included, is a dict with these keys, whose
            ``compile``, ``queue``, ``blacs`` and ``lyse`` values are this
            module's ``COMPILE_*``, ``QUEUE_*``, ``BLACS_*`` and ``LYSE_*``
            constants:

            ``shot_id``, ``sequence_id``, ``sequence_index``, ``run_number``, ``path``
                As ``submit_shots`` returns them.
            ``compile``
                ``'waiting'``, ``'compiling'``, ``'compiled'`` or ``'failed'``.
                A shot that fails to compile leaves the queue at once, with the
                compile's error as its ``message``, and the shots behind it carry
                on. ``None`` for a shot that left the queue without having
                compiled or failed to compile, and for a shot not queued whose
                batch was aborted before it. A shot not queued that fails to
                compile does not stop the rest of its batch either.
            ``queue``
                ``'queued'`` while the shot is in the queue, including a shot
                that itself holds the queue up. ``'blocked'`` when it is in the
                queue behind a shot only an operator can clear, one whose
                ``blacs`` is ``'rejected'``, so that it is not offered to BLACS
                until they do.
                ``'left'`` once it is no longer in the queue.
                ``'not queued'`` for a shot engaged or submitted with 'BLACS'
                unticked, which is compiled and never queued.
            ``blacs``
                ``'waiting'`` for a shot not yet offered to BLACS, and
                ``'running'`` once it is offered and BLACS has reported no
                outcome. Then ``'completed'``, or ``'aborted'`` or ``'failed'``
                when BLACS reported that it did not complete, after which it is
                offered again, or ``'rejected'`` when BLACS could not read it,
                which holds the queue up until an operator clears it. A shot
                deleted while BLACS had it is ``'cancelled'``: it is not
                offered again, but BLACS may still complete it. A shot that
                left keeps the last of these it had, and is ``None`` if it was
                never offered. ``None`` for a shot not queued.
            ``lyse``
                What runmanager did with a completed shot's file; it never
                hears back from lyse about the analysis. ``None`` for a shot
                that left without BLACS completing it, or was not queued, which
                lyse never gets.
                Otherwise:

                ``'waiting'``
                    Not handed to lyse yet, including while lyse does not
                    answer and runmanager will retry. Always so in the queue.
                ``'sent'``
                    lyse took the file.
                ``'rejected'``
                    lyse answered and refused the file; ``message`` is its
                    reason.
                ``'not sent'``
                    Runmanager will not send it, because Analyse was off when
                    the shot completed, or the shot was cleared while waiting
                    (the Clear button, or unticking Analyse).

                :func:`bound_for_lyse` says whether a record is ``'waiting'``
                or ``'sent'``.
            ``pending``
                Whether the shot may still reach ``blacs`` ``'completed'``, as
                far as runmanager can tell, and nothing about lyse. True for a
                shot the queue would still hand over to BLACS, and for a
                ``'cancelled'`` one, which BLACS may still complete. False for
                a ``'blocked'`` shot, a shot waiting on an operator, every
                shot that has left and every shot not queued.
            ``since``
                ``time.time()`` of the latest change to the shot's ``compile``,
                ``blacs``, ``lyse`` or ``message``, or of its leaving the
                queue. It does not move when another shot's change blocks or
                unblocks this one.
            ``message``
                Why the shot last changed: what BLACS said of its outcome, the
                compile's error, why it left the queue, or why ``lyse`` is
                ``'rejected'`` or ``'not sent'``. ``''`` if none.

        Notes
        -----
        Only some combinations of these values occur. A shot is in the queue
        when ``queue`` is ``'queued'`` or ``'blocked'``, has left when it is
        ``'left'``, and was never queued when it is ``'not queued'``:

        ==========  ======================  =============================================
        Where       When                    Then
        ==========  ======================  =============================================
        in queue    always                  lyse 'waiting'
        in queue    blacs not 'waiting'     compile 'compiled'
        in queue    blacs 'rejected'        pending False
        in queue    blacs 'cancelled'       pending True
        in queue    queue 'blocked'         pending False
        left        always                  pending False
        left        blacs 'completed'       compile 'compiled'; lyse 'waiting', 'sent',
                                            'rejected' or 'not sent'
        left        blacs not 'completed'   lyse None
        left        compile 'failed'        blacs None
        not queued  always                  blacs None; lyse None; pending False
        ==========  ======================  =============================================
        """
        return self.request('shot_status', list(shot_ids))

    def get_queue(self):
        """List the shots in runmanager's queue, the front of the queue first.

        Reads only: nothing is consumed by asking, so the queue can be asked
        about as often as wanted. A shot engaged with 'BLACS' unticked is not
        queued, and is not listed.

        Returns
        -------
        list of dict
            The record ``shot_status`` gives for each shot in the queue, in
            queue order.
        """
        return self.request('get_queue')

    def delete_shots(self, shot_ids: str | list[str]) -> list[str]:
        """Delete queued shots by one exact ID or a list of IDs, as the GUI does.

        Returns the paths of rows removed, in queue order. IDs outside the live
        queue have no effect. A running shot is marked cancelled and is never
        reoffered. Its file stays until BLACS releases it. Use
        :meth:`shot_status` to read back a cancellation. Invalid input is refused
        before any row changes.
        """
        return self.request('delete_shots', shot_ids)

    def test_compile(self):
        """Compile the first shot of the window's globals, and queue nothing.

        Compiles the shot Engage would make first, from the globals, scans and
        shuffle as they stand, into a scratch .h5 file that each test compile
        overwrites and that is removed when runmanager exits. It queues
        nothing, claims no sequence and touches no output folder, so it can be
        repeated freely to see whether a labscript file compiles. Answers only
        once the compile finishes, so the client's timeout has to outlast it;
        meanwhile runmanager answers no other remote request.

        Returns
        -------
        dict
            ``{'success': bool, 'error': str, 'path': str}``. ``error`` is ''
            on success and the compile's traceback otherwise, and ``path`` is
            the compiled shot file, which stays valid until the next
            ``test_compile``.

        Raises
        ------
        ValueError
            When no labscript file is selected, or the globals cannot be
            evaluated or expand into no shots.
        Exception
            Whatever else stops the globals being expanded.
        """
        return self.request('test_compile')

    def queue_exchange(self, outcome=None, request_shot=True):
        """Report how a shot turned out, and ask for the next one.

        ``outcome`` is None, or a dict describing the shot runmanager last
        offered: its ``shot_id``, its ``status`` (``'completed'``,
        ``'aborted'``, ``'failed'`` or ``'rejected'``), a human-readable
        ``message``, and the ``path`` actually run if that is not the path
        offered. Runmanager applies the outcome before choosing what to offer,
        so one exchange can finish one shot and take the next.

        Repeating an exchange is safe: an outcome for a row that has gone, or
        one already carrying that same failure, changes nothing. An outcome
        runmanager cannot read at all, and a failure on runmanager's side while
        it chooses what to offer, are both reported in runmanager's output
        rather than raised, and the exchange still answers normally. A caller
        that gets an answer has been heard, and must move on rather than
        sending the same outcome again.

        Returns a dict: ``state`` is ``'shot'``, ``'paused'``, ``'pending'``
        (the next shot is still compiling) or ``'none'``, and ``shot_id`` and
        ``path`` name the offered shot when there is one."""
        return self.request('queue_exchange', outcome, request_shot)
