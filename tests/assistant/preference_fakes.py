from evowiki.wikiapp import teachspec as tspec


def own_items(e):
    return [i for i in tspec.effective_spec(e.state()).items
            if i.origin not in ("default", "seed")]
