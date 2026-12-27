import os

env = os.environ.get
DATABASE_URL = env("DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato")
REDIS_URL = env("REDIS_URL", "redis://localhost:6379/0")
JWT_SECRET = env("JWT_SECRET", "")
WEBHOOK_SECRET = env("WEBHOOK_SECRET", "")
EVAL_MODE = env("EVAL_MODE", "false").lower() == "true"
ADMIN_EMAIL, ADMIN_PASSWORD = env("ADMIN_EMAIL"), env("ADMIN_PASSWORD")
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
SUPPORT_MODEL = env("SUPPORT_MODEL", "claude-haiku-5-5")

OFFER_TTL_S = float(env("OFFER_TTL_S", "30"))
OFFLINE_AFTER_S = float(env("OFFLINE_AFTER_S", "60"))
RADIUS_M = float(env("DISPATCH_RADIUS_M", "5000"))
WORKERS = int(env("DISPATCH_WORKERS", "8"))
BATCHING = env("BATCHING", "true").lower() == "true"
BATCH_SLACK_M = 500
RIDER_SPEED_MPS = 6.0
PREP_S = 15 * 60
