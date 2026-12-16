
import atexit
import logging
import os
import queue
import resource
import shutil
import socket
import signal
import subprocess
import sys
import threading

from . import begin
from . import item
from . import json
from . import meta
from . import poll
from . import protocol
from . import store
from . import time


class Daemon:
    """ The mKTL :class:`Daemon` is a facilitator for common mKTL actions taken
        in a daemon context: loading a catalog file, instantiating
        :class:`mktl.Item` instances, and commencing routine operations.

        The developer is expected to subclass the :class:`Daemon` class and
        implement a :func:`setup` method, and/or a :func:`setup_final`
        method. This subclass is the gateway between mKTL functionality and
        the domain-specific custom code appropriate for the developer's
        application.

        The *store* argument is the name of the store that this daemon is
        providing items for; *alias* is the unique name of this mKTL daemon,
        and is used to locate the catalog file that defines the items
        for which this daemon is authoritative.

        *options* is expected to be an :class:`argparse.ArgumentParser`
        instance, though in practice it can be any Python object with specific
        named attributes of interest to a :class:`Daemon` subclass; the
        *options* argument is not required. The :func:`parse_options` method
        is the entry point for subclasses to parse any configuration options
        set in this fashion; this method is invoked early in the initialization
        sequence.
    """

    def __init__(self, store, alias, options=None):

        self.logger = logging.getLogger(__name__)
        self.logger.info("mktl.Daemon starting for store %s, alias %s", store, alias)

        self.alias = alias
        self.options = options
        self.catalog = None
        self.store = None
        self.block_uuid = None
        self.runtime_uuid = None

        # Use a wrapper method to ensure the actual cleanup() only gets
        # invoked once.

        self._cleanup_invoked = False
        self._cleanup = self.cleanup
        self.cleanup = self._cleanup_wrapper
        self.shutdown = threading.Event()
        self._sub_lock = threading.Lock()

        self._previous_sigint = signal.signal(signal.SIGINT, self._cleanup_sigint)
        self._previous_sigterm = signal.signal(signal.SIGTERM, self._cleanup_sigterm)

        # Allow subclasses to parse their own configuration file prior to
        # describing or substantiating any items.

        self.parse_options(self.options)


        # Allow subclasses to provide a generated dictionary of item
        # descriptions; this hook needs to be exercised prior to any
        # queries for the authoritative UUID, since it's possible this
        # may be the first (and only) declaration of meta.authoritative()
        # that occurs for a given daemon.

        generated = self.describe_items()
        if generated:
            meta.authoritative(store, alias, generated)


        self.catalog = meta.catalog(store, alias)
        self.block_uuid = self.catalog.authoritative_uuid
        self.runtime_uuid = self.catalog.runtime_uuid

        if self.block_uuid is None:
            # This isn't supposed to happen. Catching it here just in case.
            raise RuntimeError('mktl.meta did not set my UUID!')

        self.logger.info("block UUID is %s", self.block_uuid)
        self.logger.info("runtime UUID is %s", self.runtime_uuid)

        # Use cached port numbers when possible. The ZMQError is thrown
        # when the requested port is not available; let a new one be
        # auto-assigned when that happens.

        rep, pub = _load_port(store, self.block_uuid)
        avoid = _used_ports()

        # Before we proceed let's take a moment to verify whether another
        # instance of this daemon is already running on those ports. It's
        # important to make this check before invoking the publish+request
        # servers, as they will rewrite local cache files used to remember
        # which port is being used by which UUID.

        if rep:
            self._test_port(store, rep)

        try:
            self.pub = protocol.publish.Server(port=pub, avoid=avoid)
        except ConnectionError:
            self.pub = protocol.publish.Server(port=None, avoid=avoid)

        avoid = _used_ports()

        try:
            self.rep = RequestServer(self, store, port=rep, avoid=avoid)
        except ConnectionError:
            self.rep = RequestServer(self, store, port=None, avoid=avoid)

        _save_port(store, self.block_uuid, self.rep.port, self.pub.port)

        self.logger.info("REP server listening on port %d", self.rep.port)
        self.logger.info("PUB server listening on port %d", self.pub.port)

        # A bit of a chicken and egg problem with the provenance. It can't be
        # established until the listener ports are known; we can't establish
        # the listener ports without knowing our UUID; we don't know the UUID
        # until the catalog is loaded. We're doctoring the catalog
        # after-the-fact, and thus need to refresh the local cache to ensure
        # consistency.

        block = self.catalog.authoritative_block

        if block is None:
            # Running with an empty configuration. This is not very useful,
            # but is not explicitly forbidden, so make allowances for it here.
            meta.authoritative(store, alias, dict())
            block = self.catalog.authoritative_block

        meta.add_provenance(block, self.rep.hostname, self.rep.port, self.pub.port)
        self.catalog.update(block)

        # The cached catalog needs to be in its final form before creating
        # a local Store instance. For the sake of future calls to get() we need
        # to be sure that there are no existing instances in the cache, all
        # local calls to mktl.catalog() need to retrun the instance containing
        # authoritative items.

        existing = begin._clear(store)

        if existing is None:
            pass
        else:
            # It's possible this should be a warning as opposed to a hard error.
            raise RuntimeError('the Daemon needs to be started before any client requests against its store name occur')

        self.store = begin.get(store)
        self.store._daemon = self

        # Local machinery is intact. Invoke the setup() method, which is the
        # hook for the developer to establish their own custom Item classes
        # before filling in with empty caching Item classes.

        atexit.register(self.cleanup)

        self.logger.debug('starting setup() sequence')
        poll.pause()
        self._setup_placeholders()
        self.setup()
        self._setup_builtin_items()
        self._setup_missing()

        # The catalog should now be finalized. Make sure it is written
        # out to disk so that subprocesses (if any) can load it before we're
        # fully on the air.

        self.catalog.save()

        # Apply any initial values according to the catalog contents.

        self._setup_initial_values()

        # Restore any persistent values, and enable the retention of future
        # persistent values. If there are no persistent items present for this
        # daemon the call to _restore() is a no-op, and the persistence
        # subprocess will exit.

        self._persistence = None
        self._watchdog = None

        self._restore()
        self._begin_persistence()

        # The promise is that setup_final() gets invoked after everything else
        # is ready, but before we go on the air. Polling will commence after
        # all other setup methods have completed.

        self.setup_final()
        self._setup_polling()
        poll.resume()
        self._begin_watchdog()
        self.logger.debug('setup() sequence complete')

        # Ready to go on the air.

        try:
            discovery = options.discovery
        except AttributeError:
            discovery = True

        if discovery:
            self._discovery = protocol.discover.DirectServer(self.rep.port)
            meta.announce(self.catalog[self.block_uuid])
        else:
            self.logger.info('discovery is disabled')

        self.logger.debug('daemon initialization complete')


    def add_get_handler(self, key, method):
        """ Assign a method that will be called for all GET requests for
            the specified item. See :func:`req_get() <mktl.Item.req_get>`
            for additional details on the expected behavior; inspection of the
            implementation for that method is recommended to ensure all the
            necessary actions are covered.
        """

        try:
            item = self.store[key]
        except KeyError:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        self.rep._req_get_handlers[item.full_key] = method


    def add_get_performer(self, key, method):
        """ Assign a method that will be called for all GET requests for
            the specified item. Refer to :func:`add_get_performer()
            <mktl.Item.add_get_performer>` for additional details.
        """

        key = key.lower()
        key = key.strip()

        try:
            existing = self.store._items[key]
        except KeyError:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        if existing is None or existing.authoritative == False:
            self.add_item(item.Item, key)
            existing = self.store[key]

        existing.add_get_performer(method)


    def add_handler(self, key, request, method):
        """ Assign a method that will be called for either GET or SET
            requests, determined by the *request* argument, which must be one
            of 'get' or 'set'.

            See :func:`req_get() <mktl.Item.req_get>` and :func:`req_set()
            <mktl.Item.req_set>` for additional details on the expected
            behavior; inspection of the implementation for those methods is
            recommended to ensure all the necessary actions are covered.
        """

        try:
            item = self.store[key]
        except KeyError:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        request = request.lower()
        request = request.strip()

        if request == 'get':
            self.add_get_handler(key, method)
        elif request == 'set':
            self.add_set_handler(key, method)
        else:
            raise ValueError("request must be either 'get' or 'set'")


    def add_handlers(self, handlers):
        """ This method is intended to be a single call, accepting a sequence
            of triplets mapping external methods handling GET and SET
            requests, bypassing the usual handling chain involving
            :class:`mktl.Item` instances.

            A triplet is the key for an item (omitting the store name), whether
            this is a 'get' or a 'set' handler, and a valid reference to a
            method. For example::

                ('temperature', 'get', mkwc.get_temperature)

            See :func:`req_get() <mktl.Item.req_get>` and :func:`req_set()
            <mktl.Item.req_set>` for additional details; inspection of
            the implementation for those methods is recommended to ensure all
            the necessary actions are covered.
        """

        for triplet in handlers:
            key,request,method = triplet
            self.add_handler(key, request, method)


    def add_item(self, item_class, key, *args, **kwargs):
        """ Add an :class:`mktl.Item` to this daemon instance; this is the
            entry point for establishing an authoritative item, one that will
            handle inbound get/set request and the like. The *args* and
            *kwargs* will be passed directly to the *item_class* when it is
            called to be instantiated; note that a default :class:`mktl.Item`
            takes no additional arguments, this is only meaningful for custom
            subclasses.

            The created item is returned to the caller.
        """

        key = key.lower()

        try:
            self.catalog.authoritative_items[key]
        except KeyError:
            raise KeyError("this daemon is not authoritative for the key '%s'" %(key))


        # Allow for the possibility that a daemon is establishing an
        # authoritative item where before a default item was created
        # by a just-in-time process. We cannot assume the daemon is
        # using a default Item instance; if it was, it would be enough
        # to set the .authoritative attribute and move on.

        existing = self.store._items[key]

        if existing is not None:
            try:
                placeholder = existing._authoritative_placeholder
            except AttributeError:
                placeholder = False

            if existing.authoritative and placeholder == False:
                raise KeyError('duplicate item not allowed: ' + key)

            self.rep.clear_handlers(existing.full_key)

            # It's possible that some other item registered callbacks against
            # this item before the local, authoritative variant could be
            # established; we'll want to preserve the callbacks established
            # on that previous item while replacing it with the authoritative
            # variant.

            preserved_callbacks = existing.callbacks
            existing._cleanup()
            del existing
        else:
            preserved_callbacks = tuple()


        # Instantiating the item results in a persistent reference in
        # self.store._items, there is no need to manipulate that dictionary
        # directly.

        created = item_class(self.store, key, *args, **kwargs)
        created._authoritative(self.rep, self.pub)

        if preserved_callbacks:
            created.subscribe(prime=False)

            for reference in preserved_callbacks:
                callback = reference()

                if callback:
                    created.register(callback)

        return created


    def add_performer(self, key, request, method):
        """ Assign a method that will be called for either GET or SET
            requests, determined by the *request* argument, which must be one
            of 'get' or 'set'.

            See :func:`add_get_performer() <mktl.Item.add_get_performer>` and
            :func:`add_set_performer() <mktl.Item.add_set_performer>` for
            additional details.
        """

        # Allow this method to be called before placeholder Item instances
        # have been established. The use of external performer methods,
        # rather than overriding Item.perform_get() and Item.perform_set(),
        # implies the caller will not be instantiating custom Item
        # subclasses; instantiating them now ensures any custom code is
        # exclusive.

        try:
            existing = self.store._items[key]
        except KeyError:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        if existing is None or existing.authoritative == False:
            self.add_item(item.Item, key)
            existing = self.store[key]

        existing.add_performer(request, method)


    def add_performers(self, performers):
        """ This method is intended to be a single call, accepting a sequence
            of triplets mapping external methods performing GET and SET
            requests onto the :class:`mktl.Item` instances receiving those
            requests from this daemon.

            A triplet is the key for an item (omitting the store name), whether
            this is a 'get' or a 'set' performer, and a valid reference to a
            method. For example::

                ('temperature', 'get', mkwc.get_temperature)

            See :func:`add_get_performer() <mktl.Item.add_get_performer>` and
            :func:`add_set_performer() <mktl.Item.add_set_performer>` for
            additional details.
        """

        for triplet in performers:
            key,request,method = triplet
            self.add_performer(key, request, method)


    def add_set_handler(self, key, method):
        """ Assign a method that will be called for all SET requests for
            the specified item. See :func:`req_set() <mktl.Item.req_set>` for
            additional details on the expected behavior; inspection of the
            implementation for that method is recommended to ensure all the
            necessary actions are covered.
        """

        try:
            item = self.store[key]
        except KeyError:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        self.rep._req_set_handlers[item.full_key] = method


    def add_set_performer(self, key, method):
        """ Assign a method that will be called for all SET requests for
            the specified item. Refer to :func:`add_set_performer()
            <mktl.Item.add_set_performer>` for additional details.
        """

        key = key.lower()
        key = key.strip()

        try:
            existing = self.store._items[key]
        except KeyError:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        if existing is None or existing.authoritative == False:
            self.add_item(item.Item, key)
            existing = self.store[key]

        existing.add_set_performer(method)


    def _begin_persistence(self):
        """ Start the background process responsible for updating the
            persistent value cache.
        """

        daemon = sys.argv[0]
        dirname = os.path.dirname(daemon)
        mkpersistd = os.path.join(dirname, 'mkpersistd')

        if os.path.exists(mkpersistd):
            pass
        else:
            mkpersistd = shutil.which('mkpersistd')
            if mkpersistd is None:
                self.logger.warning('mkpersistd executable not found, persistence disabled')
                return

        to_execute = list()
        to_execute.append(sys.executable)
        to_execute.append(mkpersistd)
        to_execute.append(self.store.name)
        to_execute.append(self.block_uuid)

        self._persistence = subprocess.Popen(to_execute)


    def _begin_watchdog(self):
        """ Start the background process responsible for monitoring
            configured heartbeats and terminating the daemon if they
            are no longer changing.
        """

        self._sub_lock.acquire()

        try:
            return self._begin_watchdog_protected()
        finally:
            self._sub_lock.release()


    def _begin_watchdog_protected(self):

        if self._watchdog is None:
            pass
        else:
            return

        daemon = sys.argv[0]
        dirname = os.path.dirname(daemon)
        mkwatchd = os.path.join(dirname, 'mkwatchd')

        if os.path.exists(mkwatchd):
            pass
        else:
            mkwatchd = shutil.which('mkwatchd')
            if mkwatchd is None:
                self.logger.warning('mkwatchd executable not found, heartbeat watchdog disabled')
                return

        key = '_' + self.alias + 'hrt'
        item = self.store[key]

        if item.value is None or len(item.value) == 0:
            return

        watched = list()
        keys = item.value.keys()
        for key in item.value.keys():
            period = item.value[key]

            if '.' in key:
                pass
            else:
                key = self.store.name + '.' + key

            watched.append(key)
            watched.append(str(period))

        to_execute = list()
        to_execute.append(sys.executable)
        to_execute.append(mkwatchd)
        to_execute.extend(watched)

        self._watchdog = subprocess.Popen(to_execute)


    def _restore(self):
        """ Bring back any values in the local persistent cache, and push them
            through to affected Items for handling.
        """

        loaded = _load_persistent(self.store.name, self.block_uuid)

        for key in loaded.keys():
            faux_message = loaded[key]
            try:
                item = self.store[key]
            except KeyError:
                # This item no longer exists, the previously stored value
                # cannot be restored. Ignore it.
                continue
            item.req_set(faux_message)


    def _restart_watchdog(self, *args, **kwargs):

        self._stop_watchdog()
        self._begin_watchdog()


    def _stop_persistence(self):

        if self._persistence is None:
            return

        self._persistence.terminate()
        self._persistence = None


    def _stop_watchdog(self):

        if self._watchdog is None:
            return

        self._watchdog.terminate()
        self._watchdog = None


    def cleanup(self, *args, **kwargs):
        """ Subclasses should override the :func:`cleanup` method to perform
            any/all actions prior to shutting down the daemon, such as
            publishing a "shutting down" message, or cleanly terminating a
            connection with a hardware device. This method is guaranteed to
            only be invoked a single time. The default implementation of this
            method takes no actions.
        """

        pass


    def _cleanup_sigint(self, signal_number, stack_frame):
        """ Handle SIGINT.
        """

        self.logger.info('mktl.Daemon caught SIGINT.')
        self._cleanup_wrapper()
        self.stop()

        # Honor the previous signal handler, if any.

        if callable(self._previous_sigint):
            self._previous_sigint(signal_number, stack_frame)
        elif self._previous_sigint == signal.SIG_DFL:
            signal.signal(signal_number, signal.SIG_DFL)
            try:
                # Added in Python 3.8.
                signal.raise_signal(signal_number)
            except AttributeError:
                os.kill(os.getpid(), signal_number)


    def _cleanup_sigterm(self, signal_number, stack_frame):
        """ Handle SIGTERM.
        """

        self.logger.info('mktl.Daemon caught SIGTERM.')
        self._cleanup_wrapper()
        self.stop()

        # Honor the previous signal handler, if any.

        if callable(self._previous_sigterm):
            self._previous_sigterm(signal_number, stack_frame)
        elif self._previous_sigterm == signal.SIG_DFL:
            signal.signal(signal_number, signal.SIG_DFL)
            try:
                # Added in Python 3.8.
                signal.raise_signal(signal_number)
            except AttributeError:
                os.kill(os.getpid(), signal_number)


    def _cleanup_wrapper(self, *args, **kwargs):
        """ This wrapper method has two primary objectives: to execute
            all cleanup actions required by the daemon class, and ensure
            the :func:`Daemon.cleanup` method, which is the cleanup entry
            point for custom subclasses, is only invoked a single time.
        """

        if self._cleanup_invoked:
            return
        else:
            self._cleanup_invoked = True
            self._stop_persistence()
            self._stop_watchdog()
            return self._cleanup(*args, **kwargs)


    def describe_items(self):
        """ Subclasses should override the :func:`describe_items` method to
            supplement the daemon's authoritative catalog block with any
            items whose description is generated at run time, as opposed to
            loaded from a file.

            The sole return argument is a dictionary, keyed by mKTL item
            keys, and the value is another dictionary containing the fields
            of the item description.

            For example::

              items = dict()

              items['watermelons'] = dict()
              items['watermelons']['description'] = 'Quantity of watermelons.'
              items['watermelons']['units'] = 'melons'
              items['watermelons']['persist'] = True
              items['watermelons']['type'] = 'numeric'
              items['watermelons']['format'] = "%d"

              return items

            The default implementation of this method takes no actions.
        """

        return None


    def parse_options(self, options):
        """ Subclasses should override the :func:`parse_options` method to
            interpret the :py:attr:`options` attribute, which is a
            :class:`argparse.ArgumentParser` instance, and is passed as an
            argument to this method for convenience. This method is called
            early in the initialization of the Daemon, allowing the subclass
            to establish its local configuration prior to describing or
            instantiating any items.

            For example, the options.appconfig attribute may indicate the
            location of a configparser-formatted configuration file. A subclass
            would use this method to read the file, parse its contents, and
            establish local variables for subsequent use by other methods.

            The default implementation of this method takes no actions.
        """

        pass


    # The various setup*() methods are listed in order of execution rather
    # than in alphabetical order.

    def _setup_placeholders(self):
        """ Establish a complete set of local, authoritative placeholder items;
            these may be overridden later on by custom subclasses or other
            handling. It is necessary to have these in place in order to address
            bootstrapping issues when a local authoritative item attempts to
            query a different local authoriative item during initialization.
        """

        for key in self.catalog.authoritative_items.keys():
            existing = self.store._items[key]

            if existing is None or existing.authoritative == False:
                self.add_item(item.Item, key)
                existing = self.store._items[key]
                existing._authoritative_placeholder = True


    def setup(self):
        """ Subclasses should override the :func:`setup` method to invoke
            :func:`add_item` for any custom :class:`mktl.Item` subclasses
            or otherwise execute custom code. When :func:`setup` is called
            the bulk of the :class:`Daemon` machinery is in place, but cached
            values have not been loaded, nor has the presence of this daemon
            been announced. The default implementation of this method takes
            no actions.
        """

        pass


    def _setup_builtin_items(self):
        """ Add the built-in :class:`mktl.Item` instances for this daemon.
            These items use standard suffixes applied to the unique alias
            assigned to this daemon.
        """

        # The catalog needs to be updated with these items before they
        # can be instantiated.

        block = self.catalog.authoritative_block
        items = block['items']

        key = '_' + self.alias + 'blk'
        items[key] = dict()
        items[key]['description'] = 'Universally unique identifier (UUID) for the catalog block offered by this daemon.'
        items[key]['type'] = 'string'
        items[key]['initial'] = self.block_uuid
        items[key]['settable'] = False

        key = '_' + self.alias + 'cat'
        items[key] = dict()
        items[key]['description'] = 'JSON description of all items for this daemon.'
        items[key]['settable'] = False
        items[key]['interval'] = 'once'

        key = '_' + self.alias + 'clk'
        items[key] = dict()
        items[key]['description'] = 'Uptime for this daemon.'
        items[key]['type'] = 'numeric'
        items[key]['units'] = 'seconds'
        items[key]['format'] = '%.3f'
        items[key]['settable'] = False
        items[key]['interval'] = 1

        key = '_' + self.alias + 'cpu'
        items[key] = dict()
        items[key]['description'] = 'Processor consumption by this daemon.'
        items[key]['type'] = 'numeric'
        items[key]['units'] = 'percent'
        items[key]['settable'] = False
        items[key]['format'] = '%.2f'
        items[key]['interval'] = 1

        key = '_' + self.alias + 'dev'
        items[key] = dict()
        items[key]['description'] = 'A terse description for the function of this daemon.'
        items[key]['type'] = 'string'
        items[key]['persist'] = True
        items[key]['initial'] = ''

        key = '_' + self.alias + 'host'
        items[key] = dict()
        items[key]['description'] = 'The hostname where this daemon is running.'
        items[key]['type'] = 'string'
        items[key]['initial'] = socket.getfqdn()
        items[key]['settable'] = False

        key = '_' + self.alias + 'hrt'
        items[key] = dict()
        items[key]['description'] = 'Items to use as a heartbeat for this daemon. This is a dictionary, with item keys as the keys, and a period of seconds within which that item is expected to change. The daemon will be terminated if the heartbeat stops changing.'
        items[key]['initial'] = {'_' + self.alias + 'clk': 5}
        items[key]['persist'] = True

        key = '_' + self.alias + 'mem'
        items[key] = dict()
        items[key]['description'] = 'Physical memory consumption by this daemon.'
        items[key]['type'] = 'numeric'
        items[key]['units'] = 'kilobytes'
        items[key]['settable'] = False
        items[key]['interval'] = 1

        key = '_' + self.alias + 'pid'
        items[key] = dict()
        items[key]['description'] = 'Process identifier (PID) for this daemon.'
        items[key]['type'] = 'numeric'
        items[key]['initial'] = os.getpid()
        items[key]['settable'] = False

        key = '_' + self.alias + 'uuid'
        items[key] = dict()
        items[key]['description'] = 'Universally unique identifier (UUID) for this instance of this daemon.'
        items[key]['type'] = 'string'
        items[key]['initial'] = self.runtime_uuid
        items[key]['settable'] = False

        self.catalog.update(block, save=False)
        self.store._update_catalog()


        # Instantiate any custom item subclasses for the newly defined
        # built-in items; this is only possible after the catalog
        # has been updated.

        self.add_item(DaemonCatalog, '_' + self.alias + 'cat')
        self.add_item(Uptime, '_' + self.alias + 'clk')
        self.add_item(ProcessorUsage, '_' + self.alias + 'cpu')
        self.add_item(MemoryUsage, '_' + self.alias + 'mem')

        hrt = self.add_item(item.Item, '_' + self.alias + 'hrt')
        hrt.register(self._restart_watchdog)


    def _setup_missing(self):
        """ Inspect the locally known list of :class:`mktl.Item` instances;
            create default, caching instances for any that were not previously
            populated by the call to :func:`setup`; this method is called before
            :func:`setup_final` is invoked.
        """

        for key in self.catalog.authoritative_items.keys():
            existing = self.store._items[key]

            # This catches items added during other phases of the setup()
            # sequence, for example, some built-in items may not be instantiated
            # as custom subclasses.

            if existing is None or existing.authoritative == False:
                self.add_item(item.Item, key)
                continue

            # Most Default items were already created as placeholders; remove
            # their placeholder status.

            try:
                del existing._authoritative_placeholder
            except AttributeError:
                pass


    def _setup_initial_values(self):
        """ Apply all initial values defined in the catalog for all
            local authoritative items. If a persistent value is available
            it will override the default initial value.
        """

        items = self.catalog[self.block_uuid]['items']

        for key in items.keys():

            description = items[key]
            try:
                initial = description['initial']
            except KeyError:
                continue

            item = self.store[key]
            payload = protocol.message.Payload(value=initial)
            request = protocol.message.Request('SET', item.full_key, payload)
            item.req_initialize(request)


    def setup_final(self):
        """ Subclasses should override the :func:`setup_final` method to
            execute any/all code that should occur after all :class:`mktl.Item`
            instances have been created, including any non-custom
            :class:`mktl.Item` instances, but before this daemon
            announces its availability on the local network. The default
            implementation of this method takes no actions.
        """

        pass


    def _setup_polling(self):
        """ Initiate polling for any items that have a polling interval defined
            in their per-item description.
        """

        items = self.catalog[self.block_uuid]['items']

        for key in items.keys():

            description = items[key]
            try:
                interval = description['interval']
            except KeyError:
                continue

            item = self.store[key]

            try:
                interval = interval.lower()
            except AttributeError:
                pass
            else:
                if interval == 'once':
                    item.perform_poll()
                    continue

            item.poll(interval)


    def stop(self):
        """ Request that this daemon stop execution.
        """

        self.shutdown.set()


    def _test_port(self, store, port):
        """ Look to see whether an instance of this daemon is already
            running on the cached port number, and if so, raise an
            exception to stop execution.
        """

        hostname = socket.getfqdn()
        key = store + '._catalog'
        request = protocol.message.Request('GET', key)

        try:
            payload = protocol.request.send(hostname, port, request)
        except TimeoutError:
            # Not running; perfect.
            return

        try:
            blocks = payload.value
        except AttributeError:
            # Someone answered, but there is no payload. This shouldn't
            # happen in normal circumstances, but it does happen during
            # unit testing, where 'empty' request servers are run up and
            # provide empty reponses to requests.
            blocks = dict()

        for uuid,block in blocks.items():
            alias = block['alias']

            if alias == self.alias:
                raise RuntimeError("another instance of %s is running, aborting" % (alias))

        # Otherwise something _is_ running on that port, but it's not the
        # same daemon; someone took our port number! That's unfortunate
        # but they can have it, we'll be assigned a new one.


# end of class Daemon



class _Primer:
    """ Background thread to issue priming broadcasts for a single item.
        These broadcasts automatically shut off after a hard-coded interval.
        Clients register their lack of interest by unsubscribing to the
        priming topic; if there are no subscriptions to the priming topic
        then no messages are published on the wire.
    """

    def __init__(self):
        self.interval = 0.01
        self.duration = 5
        self.item = item

        self.active = dict()

        self.notify = threading.Event()
        self.thread = threading.Thread(name='Primer', target=self.run)
        self.thread.daemon = True
        self.thread.start()


    def initiate(self, item):
        """ Begin priming broadcasts for the requested item. Broadcasts
            will cease after self.duration seconds.
        """

        now = time.time()
        self.active[item] = now + self.duration
        self.notify.set()


    def run(self):

        cached = dict()

        while True:
            self.notify.clear()

            if len(self.active) == 0:
                self.notify.wait(timeout=30)
                continue

            now = time.time()
            next = now + self.interval
            items = list(self.active.keys())

            for item in items:
                expiration = self.active[item]

                if now >= expiration:
                    del self.active[item]
                    try:
                        del cached[item]
                    except KeyError:
                        pass
                    continue

                # Refresh the cached message if the item timestamp changes
                # while this priming is taking place. This isn't an extreme
                # CPU load at 100 Hz, but caching it feels like the right
                # thing to do.

                try:
                    cached_message, cached_timestamp = cached[item]
                except KeyError:
                    cached_message = None
                    cached_timestamp = -1

                if cached_timestamp < item.timestamp:
                    payload = item.to_payload()
                    key = 'prime:' + item.full_key
                    message = protocol.message.Broadcast('PUB', key, payload)
                    cached[item] = (message, item.timestamp)
                else:
                    message = cached_message

                item.pub.publish(message)

            now = time.time()
            delay = next - now

            if delay > 0:
                time.sleep(delay)


# end of class _Primer

_primer = _Primer()



class RequestServer(protocol.request.Server):

    def __init__(self, daemon, store, *args, **kwargs):
        protocol.request.Server.__init__(self, *args, **kwargs)
        self.daemon = daemon
        self.store = store

        self._req_get_handlers = dict()
        self._req_set_handlers = dict()

        self._req_get_handlers[store + '._catalog'] = self.req_get_catalog
        self._req_get_handlers[store + '._hash'] = self.req_get_hash
        self._req_get_handlers['._hash'] = self.req_get_hash
        self._req_get_handlers['_hash'] = self.req_get_hash
        self._req_get_handlers['._uuid'] = self.req_get_uuid
        self._req_get_handlers['_uuid'] = self.req_get_uuid


    def clear_handlers(self, key):
        """ Forget all request handlers associated with the specified key.
        """

        try:
            del self._req_get_handlers[key]
        except KeyError:
            pass

        try:
            del self._req_set_handlers[key]
        except KeyError:
            pass


    def req_handler(self, request):
        """ Inspect the incoming request type and call an appropriate
            method to handle that specific request.
        """

        if request.ack:
            self.req_ack(request)

        type = request.type
        target = request.target

        if type == 'SET':
            response = self.req_set(request)
        elif type == 'GET':
            response = self.req_get(request)
        else:
            raise ValueError('unhandled request type: ' + type)

        if request.reply:
            return response
        else:
            return None


    def req_get(self, request):

        # Spin off the handling of priming, if requested. Let the rest of
        # the req_get() machinery occur in parallel.

        try:
            prime = request.payload.prime
        except AttributeError:
            prime = False

        if prime:
            self.req_prime(request)

        try:
            getter = self._req_get_handlers[request.target]
        except KeyError:
            pass
        else:
            return getter(request)


        # Look up the conventional req_get() method for this item.

        store, key = request.target.split('.', 1)

        if store != self.daemon.store.name:
            raise ValueError("this request is for %s, but this daemon is in %s" % (repr(store), repr(self.daemon.store.name)))

        block = self.daemon.catalog[self.daemon.block_uuid]
        items = block['items']
        if key in items:
            pass
        else:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        getter = self.daemon.store[key].req_get
        self._req_get_handlers[request.target] = getter
        return getter(request)


    def req_get_catalog(self, request):

        store, key = request.target.split('.', 1)

        catalog = meta.catalog(store)
        catalog = catalog._by_uuid
        payload = protocol.message.Payload(value=catalog)
        return payload


    def req_get_hash(self, request):

        target = request.target

        if target == '_hash':
            store = None
        else:
            store, key = target.split('.', 1)
            if store == '':
                store = None

        hashes = meta.get_hashes(store)
        payload = protocol.message.Payload(value=hashes)
        return payload


    def req_get_uuid(self, request):

        uuid = self.daemon.runtime_uuid
        payload = protocol.message.Payload(value=uuid)
        return payload


    def req_prime(self, request):
        """ Handle the priming portion of a GET+prime request. This involves
            creating a background thread to issue periodic broadcasts to a
            specially prefixed 'prime:' topic for this item; the broadcasts
            cease after a fixed interval.
        """

        store, key = request.target.split('.', 1)

        # The same validation checks are made in req_get(), but req_prime()
        # is invoked before those checks occur.

        if store != self.daemon.store.name:
            raise ValueError("this request is for %s, but this daemon is in %s" % (repr(store), repr(self.daemon.store.name)))

        try:
            item = self.daemon.store[key]
        except KeyError:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        if item.description['type'] == 'bulk':
            raise TypeError('refusing to prime a bulk item')

        _primer.initiate(item)


    def req_set(self, request):

        ### This may be the right place to send a publish message indicating
        ### that a set request has been received. This would largely be a
        ### debug message, structured exactly like a publish request, but
        ### with a leading 'set:' for the topic to distinguish it from anything
        ### that might be a normal broadcast.

        ### This would allow a debug client to subscribe to all messages with
        ### a leading 'set:' topic.

        try:
            setter = self._req_set_handlers[request.target]
        except KeyError:
            pass
        else:
            return setter(request)

        store, key = request.target.split('.', 1)

        if store != self.daemon.store.name:
            raise ValueError("this request is for %s, but this daemon is in %s" % (repr(store), repr(self.daemon.store.name)))

        block = self.daemon.catalog[self.daemon.block_uuid]
        items = block['items']
        if key in items:
            pass
        else:
            raise KeyError('this daemon is not authoritative for ' + repr(key))

        setter = self.daemon.store[key].req_set
        self._req_set_handlers[request.target] = setter
        return setter(request)


# end of class RequestServer



def _load_port(store, uuid):
    """ Return the REQ and PUB port numbers, if any, that were last used
        for the specified *store* and *uuid*. The numbers are returned as
        a two-item tuple (REQ, PUB). None will be returned if a specific
        value cannot be retrieved.
    """

    base_directory = meta.directory()
    port_directory = os.path.join(base_directory, 'daemon', 'port', store)
    pub_filename = os.path.join(port_directory, uuid + '.pub')
    req_filename = os.path.join(port_directory, uuid + '.req')

    try:
        pub_port = open(pub_filename, 'r').read()
    except FileNotFoundError:
        pub_port = None
    else:
        pub_port = pub_port.strip()
        pub_port = int(pub_port)

    try:
        req_port = open(req_filename, 'r').read()
    except FileNotFoundError:
        req_port = None
    else:
        req_port = req_port.strip()
        req_port = int(req_port)

    return (req_port, pub_port)



def _save_port(store, uuid, req=None, pub=None):
    """ Save a REQ or PUB port number to the local disk cache for future
        restarts of a persistent daemon.
    """

    base_directory = meta.directory()
    port_directory = os.path.join(base_directory, 'daemon', 'port', store)
    pub_filename = os.path.join(port_directory, uuid + '.pub')
    req_filename = os.path.join(port_directory, uuid + '.req')

    if os.path.exists(port_directory):
        if os.access(port_directory, os.W_OK) != True:
            raise OSError('cannot write to port directory: ' + port_directory)
    else:
        os.makedirs(port_directory, mode=0o775)

    if pub is not None:
        pub = int(pub)
        pub = str(pub)

        if os.path.exists(pub_filename):
            if os.access(pub_filename, os.W_OK) != True:
                raise OSError('cannot write to cache file: ' + pub_filename)

        pub_file = open(pub_filename, 'w')
        pub_file.write(pub + '\n')
        pub_file.close()

    if req is not None:
        req = int(req)
        req = str(req)

        if os.path.exists(req_filename):
            if os.access(req_filename, os.W_OK) != True:
                raise OSError('cannot write to cache file: ' + req_filename)

        req_file = open(req_filename, 'w')
        req_file.write(req + '\n')
        req_file.close()



def _used_ports():
    """ Return a set of port numbers that were previously in use on this host.
        There are enough ports in the available range that a previously used
        port can be "reserved" for that daemon unless/until there are no other
        ports available.
    """

    base_directory = meta.directory()
    port_directory = os.path.join(base_directory, 'daemon', 'port')

    ports = set()
    targets = list()
    targets.append(port_directory)

    if os.path.exists(port_directory):
        pass
    else:
        return ports

    for target in targets:
        if os.path.isdir(target):
            contents = os.listdir(target)
            for thing in contents:
                targets.append(os.path.join(target, thing))
            continue

        port = open(target, 'r').read()
        port = port.strip()
        port = int(port)

        ports.add(port)

    return ports




_persist_queues = dict()


def _load_persistent(store, uuid):
    """ Load any/all saved values for the specified *store* name and *uuid*.
        The values will be returned as a dictionary, with the item key as the
        dictionary key, and the value will be a
        :class:`protocol.message.Request` instance, as if it were a set request,
        so that the handling of any interpretation can be unified within the
        :class`Item` code.
    """

    loaded = dict()

    base_directory = meta.directory()
    uuid_directory = os.path.join(base_directory, 'daemon', 'persist', uuid)

    try:
        files = os.listdir(uuid_directory)
    except FileNotFoundError:
        return loaded

    for key in files:
        if key[:5] == 'bulk:':
            continue

        filename = os.path.join(uuid_directory, key)
        bulk_filename = os.path.join(uuid_directory, 'bulk:' + key)

        raw_json = open(filename, 'rb').read()

        if len(raw_json) == 0:
            continue

        # The data on-disk is expected to be the payload component of a typical
        # mKTL response or broadcast, with an adjacent file containing the bulk
        # data, if any. In other words, exactly the components that would be
        # put into a protocol.message.Message instance.

        payload = json.loads(raw_json)

        try:
            bulk = open(bulk_filename, 'rb').read()
        except FileNotFoundError:
            bulk = None

        payload = protocol.message.Payload(**payload, bulk=bulk)
        message = protocol.message.Request('SET', key, payload)
        loaded[key] = message

    return loaded



def _save_persistent(item, *args, **kwargs):
    """ Queue the Item._value attribute to be written out to disk. Additional
        arguments are ignored so that this method can be registered as a
        callback for a :class:`mktl.Item` instance.
    """

    uuid = item.description['blkid']

    try:
        pending = _persist_queues[uuid]
    except KeyError:
        pending = PendingPersistence(uuid)

    by_prefix = dict()
    payload = item.to_payload()

    try:
        bulk = payload.bulk
    except AttributeError:
        pass
    else:
        if bulk is not None:
            by_prefix['bulk'] = bulk

    by_prefix[''] = payload.encapsulate()

    pending.put((item.key, by_prefix))



def _flush_persistent(*args, **kwargs):
    """ Request that any/all background threads with queued :func:`save` calls
        flush their queue out to disk. This call will block until the flush is
        complete.

        This is only relevant when _save_persistent() is invoked, though it is
        registered with atexit in all circumstances. Most of the time it will
        be a no-op.
    """

    # Because this is so frequently a no-op, make a redundant fast check of
    # whether _persist_queues is empty. This speeds up the average case.

    if _persist_queues:
        pass
    else:
        return

    for uuid in _persist_queues.keys():
        pending = _persist_queues[uuid]
        pending.flush()


atexit.register(_flush_persistent)



class PendingPersistence:
    """ This is a helper class to accumulate saved values, and periodically
        write them out to disk.
    """

    def __init__(self, uuid):

        _persist_queues[uuid] = self

        base_directory = meta.directory()
        uuid_directory = os.path.join(base_directory, 'daemon', 'persist', uuid)

        if os.path.exists(uuid_directory):
            if os.access(uuid_directory, os.W_OK) != True:
                raise OSError('cannot write to persistent directory: ' + uuid_directory)
        else:
            os.makedirs(uuid_directory, mode=0o775)

        self.directory = uuid_directory

        try:
            # Available in Python 3.7+.
            self.queue = queue.SimpleQueue()
        except AttributeError:
            self.queue = queue.Queue()

        self.put = self.queue.put

        # Use a background poller to flush events to disk every five seconds.
        poll.start(self.flush, 5)


    def flush(self):

        pending = dict()

        while True:
            try:
                key, value = self.queue.get(block=False)
            except queue.Empty:
                break

            # Only write out the most recent value. Whatever is last in the
            # queue, that's what we will commit to disk.

            pending[key] = value


        for key in pending.keys():
            value = pending[key]

            for prefix in value.keys():
                if prefix == '':
                    filename = os.path.join(self.directory, key)
                else:
                    filename = os.path.join(self.directory, prefix + ':' + key)

                bytes = value[prefix]
                file = open(filename, 'wb')
                file.write(bytes)
                file.close()


    def put(self, *args, **kwargs):
        """ The reference to this method should be replaced when initialization
            occurs, but once in a blue moon an AttributeError exception sneaks
            through.
        """

        return self.queue.put(*args, **kwargs)


# end of class PendingPersistence



class DaemonCatalog(item.Item):

    def perform_get(self):

        uuid = self.store._daemon.block_uuid
        catalog = meta.catalog(self.store.name)
        catalog = catalog[uuid]

        return catalog


# end of class DaemonCatalog



class MemoryUsage(item.Item):

    def perform_get(self):

        resources = resource.getrusage(resource.RUSAGE_SELF)
        max_usage = resources.ru_maxrss
        return max_usage


# end of class MemoryUsage



class ProcessorUsage(item.Item):

    def __init__(self, *args, **kwargs):
        resources = resource.getrusage(resource.RUSAGE_SELF)
        self.previous_usage = resources.ru_utime + resources.ru_stime
        self.previous_time = time.time_us()

        item.Item.__init__(self, *args, **kwargs)


    def perform_get(self):

        resources = resource.getrusage(resource.RUSAGE_SELF)
        current_usage = resources.ru_utime + resources.ru_stime
        current_time = time.time_us()

        consumed = current_usage - self.previous_usage
        elapsed = current_time - self.previous_time

        self.previous_usage = current_usage
        self.previous_time = current_time

        if elapsed > 0:
            usage_percent = 100 * consumed / elapsed
        elif consumed > 0:
            usage_percent = 100
        else:
            usage_percent = 0

        return self.to_payload(usage_percent, current_time)


# end of class ProcessorUsage



class Uptime(item.Item):

    def __init__(self, *args, **kwargs):

        self.starttime = time.time()
        item.Item.__init__(self, *args, **kwargs)


    def perform_get(self):
        current_time = time.time()
        uptime = current_time - self.starttime

        return self.to_payload(uptime, time.s_to_us(current_time))


# end of class Uptime


# vim: set expandtab tabstop=8 softtabstop=4 shiftwidth=4 autoindent:
