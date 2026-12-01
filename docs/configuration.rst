Configuration
-------------

Mozci looks for a configuration file in your user config dir (e.g
``~/.config/mozci/config.toml``):

The config is a `TOML`_ file, which looks something like:

.. code-block:: toml

    [mozci]
    verbose = 1


List of Options
~~~~~~~~~~~~~~~

The following keys are valid config options.

cache
`````
This value allows you to set up a cache to store the results for future use.
This avoids the penalty of hitting expensive data sources.

The ``mozci`` module uses `cachy`_ to handle caching. Therefore the following stores are supported:

* database
* file system
* memcached
* redis

To enable caching, you'll need to configure at least one store using the ``cache.stores`` key.
Follow `cachy's configuration format`_ identically. In addition to the options ``cachy`` supports,
you can set the ``mozci.cache.retention`` key to the time in minutes before stored queries are
invalidated.

For example:

.. code-block:: toml

    [mozci.cache]
    retention = 10080  # minutes

    [mozci.cache.stores]
    file = { driver = "file", path = "/path/to/dir/to/keep/cache" }

In addition, ``mozci`` defines several custom cache stores:

* a ``seeded-file`` store. This is the same as the "file system" store,
  except you can specify a URL to initially seed your cache on creation:

.. code-block:: toml

    [mozci.cache.stores]
    file = {
        driver = "seeded-file",
        path = "/path/to/dir/to/keep/cache",
        url = "https://example.com/mozci_cache.tar.gz"
    }

Supported archive formats include ``.zip``, ``.tar``, ``.tar.gz``, ``.tar.bz2`` and ``.tar.zst``.

The config also accepts a ``reseed_interval`` (in minutes) which will re-seed the cache after the
interval expires. This assumes the URL is automatically updated by some other process.

As well as an ``archive_relpath`` config, which specifies the path to the cache data "within" the
archive. Otherwise the cache data is assumed to be right at the root of the archive.

* a ``renewing-file`` store. This is the same as the "file system" store,
  except it renews items in the cache when they are retrieved.

* an ``s3`` store, which allows caching items in a S3 bucket. It's suggested to use a S3 Object
  Expiration policy to clean up items which are not accessed for a long time: with this store,
  items accessed when less than half of their lifetime is left are copied onto themselves to
  renew it (items without an expiration are never copied). Example configuration:

.. code-block:: toml

    [mozci.cache.stores]
    s3 = {
        driver = "s3",
        bucket = "myBucket",
        prefix = "data/mozci_cache/"
    }

The ``compressedpickle`` serializer stores items as pickles compressed with zstd, with the
level set by the ``mozci.cache.compression_level`` key (default: ``15``). Higher levels make
items a little smaller, but are much slower to compress (e.g. the maximum, ``22``, is about 6
times slower, for items less than 10% smaller).

.. code-block:: toml

    [mozci.cache]
    serializer = "compressedpickle"
    compression_level = 15

data_sources
````````````

Mozci can retrieve data from many different sources, e.g treeherder, taskcluster, hg.mozilla.org, etc.
Often these sources can provide the same data, but may have different runtime characteristics. For
example, some may not have realtime data, might require authentication or might take a really long
time.

You can choose which sources you want to use with this key. For example:

.. code-block:: toml

    [mozci]
    data_sources = ["treeherder_client", "taskcluster"]

The above will first try to fulfill any data requirements using the
``treeherder_client`` source. But if that source is unable to fulfill the
contract, the ``taskcluster`` source will be used as a backup.

Available sources are defined in the :class:`~mozci.data.DataHandler` class.

user_agent
``````````

The ``User-Agent`` header sent with mozci's HTTP requests, e.g. to hg.mozilla.org, Treeherder and
Taskcluster. Projects using ``mozci`` as a library must set it to identify themselves, otherwise
mozci raises a ``KeyError`` on its first request. The ``mozci`` CLI defaults it to ``mozci``.

.. code-block:: toml

    [mozci]
    user_agent = "my-project"

It can also be set from code, before mozci makes any request:

.. code-block:: python

    from mozci import config

    config.set(user_agent="my-project")

thread_pool_size
````````````````

The number of threads retrieving the results of the tasks of a push, e.g. their
errorsummary artifacts (default: Python's ``ThreadPoolExecutor`` default, i.e.
the number of CPUs plus 4, up to 32). Retrieving results mostly waits for HTTP
requests, so a larger pool speeds it up on machines with few CPUs. It can be set
from code before mozci retrieves the tasks of a push.

.. code-block:: toml

    [mozci]
    thread_pool_size = 64

verbose
```````

Enable verbose logging (default: ``0``). Setting this to ``1`` enables debug
logging, while setting it to ``2`` enables trace logging.

flaky_group_min_rate, flaky_group_max_failures
``````````````````````````````````````````````

Failures of groups classified as "fixed by commit" are considered intermittent
when the group failed on at most ``flaky_group_max_failures`` (default: ``1``)
tasks on the push and the following pushes until its backout, on any
configuration (sheriffs sometimes attribute such failures to a nearby backout),
and:

- the group is flaky: in the 30 days before the push, its failures classified as
  intermittent were at least ``flaky_group_min_rate`` (default: ``0.005``) of its
  runs, on the job types (e.g. ``test-linux2404-64/opt-mochitest-browser-chrome``)
  of the failing tasks, as groups are often flaky on some platforms only. This
  information comes from the daily ``source-test-file-metadata-test-info-all``
  task on mozilla-central;
- or the push was relanded after its backout with changes to tests of other
  groups, and neither the push nor its reland modified tests of this one (the
  tests broken by the push were fixed, and this group wasn't among them).

Only the tasks where the group failed are considered (a task can fail because of
other groups). Classifications are kept if the failure is new, i.e. Treeherder
reports a failure line about the group which is new in the revision and matches
no known bug, or a failure
line of the group which matches no bug also appears in another task of the push
classified as "fixed by commit". When Treeherder has no failure lines for the
task (e.g. when its log was too large to be parsed), classifications are kept if
the group crashed with a signature which also crashed another test on the push,
according to the errorsummary of the tasks classified as "fixed by commit", or
if that can't be checked. Classifications are also kept when the group, unless
it is flaky, failed on the same job types with another landing of the commits of
the push (before it, or after its backout), until that landing was backed out.

.. _TOML: http://github.com/toml-lang/toml
.. _cachy: https://github.com/sdispater/cachy
.. _cachy's configuration format: https://cachy.readthedocs.io/en/latest/configuration.html

autoclassification
``````````````````

Mozci controls which push classification results can be automatically processed by third-party tools (like Treeherder), using a feature flag and a set of filters for test names.

The feature can be fully disabled by setting `enabled` to `false`.

.. code-block:: toml

    [mozci.autoclassification]
    enabled = true
    test-suite-names = [
      "test-linux64-*/opt-mochitest-*",
      "*wpt*",
    ]


Each value in the list of `test-suite-names` support [fnmatch](https://docs.python.org/3/library/fnmatch.html#fnmatch.fnmatch) syntax to allow glob-like syntax (using `*` for wildcard and `?` for single characters).

The configuration above will enable autoclassification for tests matching `test-linux64-*/opt-mochitest-*` or `*wpt*`

Finally, the JSON classification output is extended to have an `autoclassify` boolean flag on each failure details payload, to check if this specific result should be processed.
