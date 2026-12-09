import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from study_room_sniper import create_app


app = create_app()


if __name__ == "__main__":
    app.run(debug=app.config["DEBUG"])
