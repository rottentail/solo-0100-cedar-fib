from dataclasses import dataclass


@dataclass(frozen=True)
class ReadView:
    revision: int
    active: dict
    layers: tuple

    def version(self, prefix):
        if prefix in self.active:
            return self.active[prefix]
        for layer in reversed(self.layers):
            version = layer.entries.get(prefix)
            if version is not None:
                return version
        return None

    def merged(self):
        rows = {}
        for layer in self.layers:
            rows.update(layer.entries)
        rows.update(self.active)
        return rows

    def table(self):
        for prefix, version in sorted(self.merged().items()):
            if version.outlet is not None:
                yield prefix, version
