import os

# The policy check asks the model; the test suite must not reach the network.
os.environ.setdefault("SERVER_RUNNER_POLICY", "off")
