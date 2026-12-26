import json
import os
import sys
import unittest

os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
suite = unittest.defaultTestLoader.discover('tests')
planned = suite.countTestCases()
result = unittest.TextTestRunner(verbosity=2).run(suite)
failed = len(result.errors) + len(result.failures) + len(result.unexpectedSuccesses)
passed = result.testsRun - failed - len(result.skipped)
print(json.dumps(dict(planned=planned, passed=passed, failed=failed)))
sys.exit(not result.wasSuccessful() or not planned)
