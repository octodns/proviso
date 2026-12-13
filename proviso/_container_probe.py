#
# Runs inside a target's container, see proviso.container. Its source is
# passed to ``python -I -c``, so it must be self-contained: the standard
# library and the image's pip only, in syntax that Python 3.7 accepts.
#

"""Print the interpreter's version, marker environment and wheel tags.

Writes one JSON object to stdout. Exit status: 0 ok, 3 pip's vendored
packaging can't be imported, 4 internal error. 1 is left to the container
engine.
"""

import json
import sys

EXIT_OK = 0
EXIT_NO_PACKAGING = 3
EXIT_INTERNAL = 4


def probe():
    try:
        from pip._vendor.packaging import markers, tags
    except Exception as e:
        sys.stderr.write(
            "unable to import pip's vendored packaging: %s: %s\n"
            % (type(e).__name__, e)
        )
        return EXIT_NO_PACKAGING
    out = {
        'python': list(sys.version_info[:3]),
        'markers': markers.default_environment(),
        'tags': [str(tag) for tag in tags.sys_tags()],
    }
    json.dump(out, sys.stdout)
    return EXIT_OK


def main():
    try:
        return probe()
    except Exception as e:
        sys.stderr.write('probe failed: %s: %s\n' % (type(e).__name__, e))
        return EXIT_INTERNAL


if __name__ == '__main__':
    sys.exit(main())
