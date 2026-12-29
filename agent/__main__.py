"""Entrée de l'agent : vérifie Python avant de charger le reste."""
import sys

if sys.version_info < (3, 8):
    sys.stderr.write(
        "fossor-agent : Python 3.8 ou plus récent est requis (version présente : %d.%d).\n"
        % sys.version_info[:2]
    )
    sys.exit(3)

from fossor_agent import main  # noqa: E402

sys.exit(main())
