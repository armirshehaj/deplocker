"""The test database's address: the application's own, naming TEST_DB as its
database."""

import re

from app.core import settings
from app.core.database import DATABASE_URL

TEST_DB_URL = re.sub(r"\/(?!.*\/).*", f"/{settings.TEST_DB}", DATABASE_URL)
