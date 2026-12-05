import typing

from .. import utils
from . import Repo


class RepoOrigin:
    schema: typing.ClassVar[dict] = {
        "type": "object",
        "properties": {
            "repoid": {"type": "string"},
            "baseurl": {"type": "string"},
            "varsFromImage": {"type": "string"},
            "varsFromContainerfile": utils.CONTAINERFILE_SCHEMA,
        },
        "required": ["repoid"],
        "anyOf": [
            {"required": ["baseurl"]},
            {"required": ["metalink"]},
            {"required": ["mirrorlist"]},
        ],
    }

    def __init__(self, config_dir, variables=None, tls_verify=None):
        self.config_dir = config_dir
        self.variables = variables or {}
        self.tls_verify = tls_verify

    def collect(self, sources):
        for source in sources:
            vars = utils.get_labels(
                source,
                self.config_dir,
                base_vars=self.variables,
                tls_verify=self.tls_verify,
            )
            for key in ("baseurl", "metalink", "mirrorlist"):
                if key in source:
                    source[key] = utils.subst_vars(source[key], vars)
            yield Repo.from_dict(source)
