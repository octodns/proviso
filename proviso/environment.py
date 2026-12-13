#
#
#

from packaging.tags import Tag, parse_tag


class TargetEnvironment:
    """What the resolver takes from a target interpreter besides its version.

    markers is the target's complete PEP 508 marker environment, all of the
    keys packaging's ``default_environment()`` returns. It must be complete
    because ``Marker.evaluate`` silently fills any missing key from the
    running interpreter.

    tags is the target's supported wheel tags, most preferred first, as
    ``packaging.tags.Tag`` objects or strings like
    ``cp312-cp312-manylinux_2_41_x86_64``. It's stored as a tuple of Tags.
    None means the tags are derived from the running interpreter.
    """

    def __init__(self, markers, tags=None):
        self.markers = dict(markers)
        if tags is None:
            self.tags = None
        else:
            self.tags = tuple(self._tag(tag) for tag in tags)

    @staticmethod
    def _tag(tag):
        if isinstance(tag, Tag):
            return tag
        # A string of a single tag gives exactly one
        (parsed,) = parse_tag(tag)
        return parsed

    def __repr__(self):
        return f'TargetEnvironment({self.markers!r}, {self.tags!r})'
