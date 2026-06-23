"""Settings loaded from environment / .env."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    devin_api_key: str          # cog_...  (Devin v3 service-user key)
    devin_org_id: str           # org-...
    github_webhook_secret: str  # shared secret used to verify incoming webhooks (HMAC)

    breaking_label: str = "risk:breaking-change"
    bot_denylist: str = "dependabot[bot],renovate[bot],github-actions[bot],pre-commit-ci[bot]"

    # Human-in-the-loop: the comment a maintainer posts to approve the apply stage.
    apply_command: str = "/devin apply"
    # Comment author_association values allowed to approve (GitHub-provided).
    approver_associations: str = "OWNER,MEMBER,COLLABORATOR"

    @property
    def bots(self) -> set[str]:
        return {s.strip() for s in self.bot_denylist.split(",") if s.strip()}

    @property
    def approvers(self) -> set[str]:
        return {a.strip().upper() for a in self.approver_associations.split(",") if a.strip()}


def get_settings() -> Settings:
    return Settings()
