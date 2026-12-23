"""The forge's model binding (live-run finding 1): every forge model call carries the account it
is billed to, so `llm_call.cost` and `propose`'s `cost_usd` are real. `propose` refuses any other
converse (`ForgeMisconfigured`). The group is the caller's: "page" for request_tool in a page write,
"assistant" in a chat turn, "rsi" for a harness improver round.
All forge calls route uniformly via the gateway's 6-role area config (`rsi`, `page`, `assistant`)
with no hardcoded vendor override."""

from dataclasses import dataclass
from typing import Any, Protocol

from evowiki.llm.chat import ChatRequest, ChatTurn
from evowiki.llm.models import LLMCall
from evowiki.llm.usage import Account

ROLE = "generator"


class _Gw(Protocol):
    def converse(self, role: Any, request: ChatRequest, *, account: Account | None = None
                 ) -> tuple[ChatTurn, LLMCall]: ...


@dataclass(frozen=True)
class ForgeConverse:
    gateway: _Gw
    account: Account

    def __call__(self, req: ChatRequest) -> tuple[ChatTurn, LLMCall]:
        return self.gateway.converse(ROLE, req, account=self.account)


def accounted(converse: object) -> bool:
    return isinstance(converse, ForgeConverse) and isinstance(converse.account, Account)
