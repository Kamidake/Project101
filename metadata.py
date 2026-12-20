Run python -m unittest discover -s tests -v
test_metadata (unittest.loader._FailedTest.test_metadata) ... ERROR
test_scraper (unittest.loader._FailedTest.test_scraper) ... ERROR

======================================================================
ERROR: test_metadata (unittest.loader._FailedTest.test_metadata)
----------------------------------------------------------------------
ImportError: Failed to import test module: test_metadata
Traceback (most recent call last):
  File "/opt/hostedtoolcache/Python/3.12.16/x64/lib/python3.12/unittest/loader.py", line 396, in _find_test_path
    module = self._get_module_from_name(name)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/opt/hostedtoolcache/Python/3.12.16/x64/lib/python3.12/unittest/loader.py", line 339, in _get_module_from_name
    __import__(name)
  File "/home/runner/work/Project101/Project101/tests/test_metadata.py", line 3, in <module>
    from metadata import active, clean_title, decorate, direct_sources, ppv_catalog
  File "/home/runner/work/Project101/Project101/metadata.py", line 170
    break
         ^
SyntaxError: expected 'except' or 'finally' block


======================================================================
ERROR: test_scraper (unittest.loader._FailedTest.test_scraper)
----------------------------------------------------------------------
ImportError: Failed to import test module: test_scraper
Traceback (most recent call last):
  File "/opt/hostedtoolcache/Python/3.12.16/x64/lib/python3.12/unittest/loader.py", line 396, in _find_test_path
    module = self._get_module_from_name(name)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/opt/hostedtoolcache/Python/3.12.16/x64/lib/python3.12/unittest/loader.py", line 339, in _get_module_from_name
    __import__(name)
  File "/home/runner/work/Project101/Project101/tests/test_scraper.py", line 3, in <module>
    import scraper
  File "/home/runner/work/Project101/Project101/scraper.py", line 14, in <module>
    from metadata import clean_title, decorate, ppv_catalog, roxie_group
  File "/home/runner/work/Project101/Project101/metadata.py", line 170
    break
         ^
SyntaxError: expected 'except' or 'finally' block


----------------------------------------------------------------------
Ran 2 tests in 0.000s

FAILED (errors=2)
Error: Process completed with exit code 1.
