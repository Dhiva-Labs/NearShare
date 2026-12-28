"""Nothing in here may show up on anybody's phone: the tests, also while a
package is built, keep to this computer."""

import os

os.environ["NEARSHARE_NETWORK"] = "loopback"
