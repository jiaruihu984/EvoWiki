"""/wiki/* wire shapes (the E2 web window builds against these). Inputs `*In` forbid extra
fields; outputs `*Out`. SSE payloads are `*Event` models; event names are ORGANIZE_EVENTS.
Validation messages are Chinese.

SSE streams end (connection closed) right after `done` or `error`. Results are structured; the
only free text is LLM-written content (why, profile, cue, body, link text, proposal why, guideline
evidence, ask answer, group name) and organizer-lane conflict messages. CatalogOut carries `names` (id ->
display name; 「未命名概念」/「未命名页面」 when unknown) for every id its structured fields reference."""

# Endpoints (method path [In] → Out):
# (a goal is made by the assistant's goal_new action: /wiki/bot/actions/{id}/approve)
# POST /wiki/goals/{draft_id}/answers AnswersIn → GoalDraftOut (201; the next round, or finished)
# POST /wiki/goals/{draft_id}/stop → GoalDraftOut (201; the user's 「够了，开始学」: finish now)
# GET /wiki/goals/{draft_id} → GoalDraftOut (an open draft's current round, or what it finished as;
#   404 unknown draft, 409 a draft from before S1 / a result that is gone)
# GET /wiki/maps/{map_id} → GoalMapOut
# POST /wiki/maps/{map_id}/edits MapEditIn → MapEditOut (reorder / drop / rename / add / insert,
#   all or none; `undo` = the inverse ops; 404 unknown map, 422 unknown id or an edit that cannot
#   apply, 409 a block whose diagnosis is open / that is being learned, a stale undo)
# POST /wiki/maps/{map_id}/regions/{node_id}/enter → GoalDraftOut (201; any map node: its parts
#   shown → map_id; a point → its round or its path)
# POST /wiki/readings/{reading_id}/units/{unit_id}/open ReadingUnitOpenIn → ReadingUnitOpenOut
#   (「看这一段」 when not analyzed: 0–2 calls; `start` → the reading page; 404 unknown reading /
#   unit, 409 a skipped unit, 502 an analysis unusable twice)
# POST /wiki/readings/{reading_id}/units/{unit_id}/uses ReadingUseIn → ReadingUnitOut (409 not
#   analyzed yet; 422 unknown node / the unit's own point)
# POST /wiki/pages/{id}/organize → SSE ORGANIZE_EVENTS (payloads: ORGANIZE_PAYLOADS)
# GET /wiki/pages/{id} → PageOut
# POST /wiki/pages/{id}/sections/{sid}/fold FoldIn → SectionOut
# POST /wiki/pages/{id}/sections/{sid}/pin PinIn → SectionOut
# POST /wiki/pages/{id}/lecture → LectureOut
# POST /wiki/pages/{id}/sections/{sid}/feedback FeedbackIn → FeedbackOut
# POST /wiki/pages/{id}/checks/{sid} CheckAnswerIn → CheckAnswerOut
# POST /wiki/pages/{id}/done → DoneOut
# POST /wiki/pages/{id}/collapse → ShelveOut (收为参考卡; 409 not shelvable)
# POST /wiki/pages/{id}/expand → ShelveOut (恢复成完整页; 409 not shelved)
# GET /wiki → CatalogOut
# GET /wiki/k → KGridOut
# POST /wiki/k/cells/{cell}/declare DeclareIn → DeclareOut
# GET /wiki/settings → SettingsIO
# PUT /wiki/settings SettingsIO → SettingsIO
# GET /wiki/paths/{path_id} → PathOut
# POST /wiki/paths/{path_id}/next → PathNextOut (then POST /wiki/pages/{page_id}/organize)
# POST /wiki/paths/{path_id}/pages/{index}/done → PathPageDoneOut (index is 1-based; 409 not started)
# POST /wiki/paths/{path_id}/edits PathEditIn → PathEditOut (indices 0-based into the shown path)
# POST /wiki/paths/{path_id}/replan → PathEditOut (LLM; the user's edits are kept)
# POST /wiki/nodes/{node_id}/want NodeWantIn → NodeActionOut (我想学这个)
# GET /wiki/graph → GraphOut (0 calls)
# GET /wiki/review/today → ReviewTodayOut
# POST /wiki/review/grade ReviewGradeIn → ReviewGradeOut
# POST /wiki/pages/{id}/refine → RefineJobOut (202; a whole-page rewrite, no UI uses it)
# GET /wiki/pages/{id}/refine → RefineJobOut (latest job; job None = never refined)
# GET /wiki/assets/{asset_id} → the interactive's HTML (CSP: no network; sandbox allow-scripts)
# GET /wiki/assets/{asset_id}/meta → AssetMeta
# POST /wiki/assets/{asset_id}/results BlockResultsIn → BlockResultsOut
# GET /wiki/assets/{asset_id}/progress → BlockProgressOut
# GET /wiki/pages/{id}/exam → PageExamOut (the page's 真题: a quiz asset for the keyed objective items,
#   the rest as open items; 404 unknown page)
# POST /wiki/exam/items/{item_id}/self ExamSelfIn → ExamSelfOut (404 unknown item, 422 right / wrong
#   on an item without a key)
# GET /wiki/teach/spec → TeachSpecOut
# GET /wiki/teach/versions → TeachVersionsOut
# GET /wiki/teach/versions/{v} → TeachSpecOut (that version; 404 unknown)
# POST /wiki/teach/versions/{v}/restore[?base_version=] → TeachSpecOut (a new version)
# POST /wiki/teach/items[?base_version=] SpecItemIn → TeachSpecOut (201; the new item is last)
# PATCH /wiki/teach/items/{id}[?base_version=] SpecItemPatchIn → TeachSpecOut
# DELETE /wiki/teach/items/{id}[?base_version=] → TeachSpecOut
# PUT /wiki/teach/params[?base_version=] RepParams → TeachSpecOut
# POST /wiki/teach/exemplars[?base_version=] ExemplarIn → TeachSpecOut (201; the new one is last)
# DELETE /wiki/teach/exemplars/{id}[?base_version=] → TeachSpecOut
# POST /wiki/pages/{id}/feedback PageFeedbackIn → SignalCreatedOut (201)
# POST /wiki/pages/{id}/hand-edit HandEditIn → HandEditOut
# POST /wiki/pages/{id}/hand-edit/{edit_id}/undo → HandEditOut
# GET /wiki/teach/signals[?after=&limit=&kinds=] → SignalsOut
# GET /wiki/engine → EngineOut (the 参数 tab: prompts in use + θ_infer)
# GET /wiki/prompts → list[PromptStepOut] (Prompt 设置: every model step's guidance)
# PUT /wiki/prompts/{step} PromptIn → PromptStepOut (422 plain reason; 404 unknown step)
# DELETE /wiki/prompts/{step} → PromptStepOut (back to the default wording)

import json as json
from typing import Annotated as Annotated
from typing import Any as Any
from typing import Literal as Literal

from pydantic import AwareDatetime as AwareDatetime
from pydantic import BaseModel as BaseModel
from pydantic import ConfigDict as ConfigDict
from pydantic import Field as Field
from pydantic import field_validator as field_validator
from pydantic import model_validator as model_validator

from evowiki.deep.evoui.contracts import MAX_OPTIONS as MAX_OPTIONS
from evowiki.goals.contracts import Aspect as Aspect
from evowiki.goals.contracts import Band as Band
from evowiki.goals.contracts import ConceptRole as ConceptRole
from evowiki.goals.contracts import SectionRole as SectionRole
from evowiki.goals.language import Language as Language
from evowiki.goals.reading_annotations import ReadingKey as ReadingKey
from evowiki.goals.regions import MapNode as MapNode
from evowiki.goals.review import Grade as Grade
from evowiki.goals.review import Period as Period
from evowiki.rules.events import DecisionVia as DecisionVia
from evowiki.sources.models import SourceKind as SourceKind
from evowiki.store.artifacts import ARTIFACT_PATTERN as ARTIFACT_PATTERN
from evowiki.teach.contracts import MAX_ITEM_TEXT as MAX_ITEM_TEXT
from evowiki.teach.contracts import SUGGESTED_SPEC_ITEMS as SUGGESTED_SPEC_ITEMS
from evowiki.teach.contracts import CardFeedbackKind as CardFeedbackKind
from evowiki.teach.contracts import Exemplar as Exemplar
from evowiki.teach.contracts import RepParams as RepParams
from evowiki.teach.contracts import Signal as Signal
from evowiki.teach.contracts import SpecItem as SpecItem
from evowiki.teach.contracts import SpecScope as SpecScope
from evowiki.wikiapp.events import SpecAction as SpecAction

from .blocks import MAX_BLOCK_EVENTS as MAX_BLOCK_EVENTS
from .blocks import MAX_EVENT_RESPONSE_CHARS as MAX_EVENT_RESPONSE_CHARS
from .blocks import MAX_PROGRESS_CHARS as MAX_PROGRESS_CHARS
from .blocks import MAX_REVISION as MAX_REVISION
from .blocks import AssetGeneratedIn as AssetGeneratedIn
from .blocks import AssetGeneratedOut as AssetGeneratedOut
from .blocks import BlockAnswerIn as BlockAnswerIn
from .blocks import BlockAnswerOut as BlockAnswerOut
from .blocks import BlockCaseOut as BlockCaseOut
from .blocks import BlockEventIn as BlockEventIn
from .blocks import BlockEventOut as BlockEventOut
from .blocks import BlockEventStatus as BlockEventStatus
from .blocks import BlockEventType as BlockEventType
from .blocks import BlockProgressIn as BlockProgressIn
from .blocks import BlockProgressOut as BlockProgressOut
from .blocks import BlockResultsIn as BlockResultsIn
from .blocks import BlockResultsOut as BlockResultsOut
from .common import IDK as IDK
from .common import CellChangeOut as CellChangeOut
from .common import CellOut as CellOut
from .common import Changed as Changed
from .common import ChangeOut as ChangeOut
from .common import ConflictKind as ConflictKind
from .common import ConflictOut as ConflictOut
from .common import DiffNoteOut as DiffNoteOut
from .common import _In as _In
from .goals import AnswerResultOut as AnswerResultOut
from .goals import AnswersIn as AnswersIn
from .goals import DraftConceptOut as DraftConceptOut
from .goals import DraftNotesOut as DraftNotesOut
from .goals import GoalDraftOut as GoalDraftOut
from .goals import GoalMapOut as GoalMapOut
from .goals import MapAddIn as MapAddIn
from .goals import MapCardOut as MapCardOut
from .goals import MapDropIn as MapDropIn
from .goals import MapEditIn as MapEditIn
from .goals import MapEditOpIn as MapEditOpIn
from .goals import MapEditOut as MapEditOut
from .goals import MapInsertIn as MapInsertIn
from .goals import MapLinksIn as MapLinksIn
from .goals import MapNodeEnter as MapNodeEnter
from .goals import MapNodeKind as MapNodeKind
from .goals import MapNodeOut as MapNodeOut
from .goals import MapNodeState as MapNodeState
from .goals import MapRenameIn as MapRenameIn
from .goals import MapReorderIn as MapReorderIn
from .goals import NodeDecisionOut as NodeDecisionOut
from .goals import OptionMeans as OptionMeans
from .goals import QuestionIntent as QuestionIntent
from .goals import QuestionKind as QuestionKind
from .goals import QuestionOut as QuestionOut
from .goals import ReadingOut as ReadingOut
from .goals import ReadingPointOut as ReadingPointOut
from .goals import ReadingProgressOut as ReadingProgressOut
from .goals import ReadingUnitOpenIn as ReadingUnitOpenIn
from .goals import ReadingUnitOpenOut as ReadingUnitOpenOut
from .goals import ReadingUnitOut as ReadingUnitOut
from .goals import ReadingUnitStatus as ReadingUnitStatus
from .goals import ReadingUseIn as ReadingUseIn
from .goals import _name_text as _name_text
from .graph import DomainOut as DomainOut
from .graph import GoalOut as GoalOut
from .graph import GoalPathOut as GoalPathOut
from .graph import GraphBlockIn as GraphBlockIn
from .graph import GraphNodeOut as GraphNodeOut
from .graph import GraphOut as GraphOut
from .graph import GraphPlacesIn as GraphPlacesIn
from .graph import GraphPlacesOut as GraphPlacesOut
from .graph import GroupOut as GroupOut
from .graph import RelationKind as RelationKind
from .graph import RelationOut as RelationOut
from .graph import ShareBand as ShareBand
from .graph import SplitIn as SplitIn
from .graph import SplitOut as SplitOut
from .memory_teach import DEFAULT_SIGNAL_LIMIT as DEFAULT_SIGNAL_LIMIT
from .memory_teach import MAX_NOTE_SUMMARY as MAX_NOTE_SUMMARY
from .memory_teach import MAX_SIGNAL_LIMIT as MAX_SIGNAL_LIMIT
from .memory_teach import ExemplarIn as ExemplarIn
from .memory_teach import HandEditIn as HandEditIn
from .memory_teach import HandEditOut as HandEditOut
from .memory_teach import HandEditRemovedIn as HandEditRemovedIn
from .memory_teach import HandEditSectionIn as HandEditSectionIn
from .memory_teach import RuleDecisionOut as RuleDecisionOut
from .memory_teach import SignalCreatedOut as SignalCreatedOut
from .memory_teach import SignalsOut as SignalsOut
from .memory_teach import SpecItemIn as SpecItemIn
from .memory_teach import SpecItemPatchIn as SpecItemPatchIn
from .memory_teach import TeachSpecOut as TeachSpecOut
from .memory_teach import TeachVersionOut as TeachVersionOut
from .memory_teach import TeachVersionsOut as TeachVersionsOut
from .memory_teach import VaultNoteExemplarIn as VaultNoteExemplarIn
from .memory_teach import WikiPageExemplarIn as WikiPageExemplarIn
from .pages import ORGANIZE_EVENTS as ORGANIZE_EVENTS
from .pages import ORGANIZE_PAYLOADS as ORGANIZE_PAYLOADS
from .pages import REWRITE_PAYLOADS as REWRITE_PAYLOADS
from .pages import CheckAnswerIn as CheckAnswerIn
from .pages import CheckAnswerOut as CheckAnswerOut
from .pages import CheckOut as CheckOut
from .pages import CitationGroupOut as CitationGroupOut
from .pages import CitationPassageOut as CitationPassageOut
from .pages import DroppedCheckOut as DroppedCheckOut
from .pages import ErrorEvent as ErrorEvent
from .pages import FeedbackIn as FeedbackIn
from .pages import FeedbackMarkOut as FeedbackMarkOut
from .pages import FeedbackOut as FeedbackOut
from .pages import FoldIn as FoldIn
from .pages import GoalNoteOut as GoalNoteOut
from .pages import HandEditMarkOut as HandEditMarkOut
from .pages import LectureOut as LectureOut
from .pages import OrganizeDoneEvent as OrganizeDoneEvent
from .pages import OutlineEvent as OutlineEvent
from .pages import PageOut as PageOut
from .pages import PageSourceOut as PageSourceOut
from .pages import PageState as PageState
from .pages import PageWriteOut as PageWriteOut
from .pages import PathPageStatus as PathPageStatus
from .pages import PinIn as PinIn
from .pages import PlanningEvent as PlanningEvent
from .pages import ReviewFirstIn as ReviewFirstIn
from .pages import ReviewFirstOut as ReviewFirstOut
from .pages import RewriteDoneEvent as RewriteDoneEvent
from .pages import SectionAddedEvent as SectionAddedEvent
from .pages import SectionDeltaEvent as SectionDeltaEvent
from .pages import SectionDoneEvent as SectionDoneEvent
from .pages import SectionOut as SectionOut
from .pages import StepOut as StepOut
from .pages import WriteProgressOut as WriteProgressOut
from .pages import WriterEvent as WriterEvent
from .pages import WriterOut as WriterOut
from .paths import BlockOut as BlockOut
from .paths import FileOut as FileOut
from .paths import GoalProgressOut as GoalProgressOut
from .paths import NodeActionOut as NodeActionOut
from .paths import NodeWantIn as NodeWantIn
from .paths import PageChangesOut as PageChangesOut
from .paths import PageProgressOut as PageProgressOut
from .paths import PathAddIn as PathAddIn
from .paths import PathCardOut as PathCardOut
from .paths import PathConceptOut as PathConceptOut
from .paths import PathEditIn as PathEditIn
from .paths import PathEditOut as PathEditOut
from .paths import PathItemOut as PathItemOut
from .paths import PathMoveIn as PathMoveIn
from .paths import PathNextIn as PathNextIn
from .paths import PathNextOut as PathNextOut
from .paths import PathOut as PathOut
from .paths import PathPageDoneOut as PathPageDoneOut
from .paths import PathPageOut as PathPageOut
from .paths import PathRemoveIn as PathRemoveIn
from .paths import PathRetitleIn as PathRetitleIn
from .paths import PathUnremoveIn as PathUnremoveIn
from .paths import PrefetchOut as PrefetchOut
from .paths import ProgressOut as ProgressOut
from .paths import SplitUndoIn as SplitUndoIn
from .paths import WriteOut as WriteOut
from .review import CONFIDENCE_LABEL as CONFIDENCE_LABEL
from .review import AssistantQuoteOut as AssistantQuoteOut
from .review import BandChangeOut as BandChangeOut
from .review import CheckFollowupIn as CheckFollowupIn
from .review import CheckFollowupOut as CheckFollowupOut
from .review import ConfidenceChoice as ConfidenceChoice
from .review import ConfirmAnswerIn as ConfirmAnswerIn
from .review import ConfirmAnswerOut as ConfirmAnswerOut
from .review import ConfirmCardOut as ConfirmCardOut
from .review import DigestOut as DigestOut
from .review import DoneOut as DoneOut
from .review import FadingOut as FadingOut
from .review import FollowupChoice as FollowupChoice
from .review import ReviewCheckOut as ReviewCheckOut
from .review import ReviewCountsOut as ReviewCountsOut
from .review import ReviewGradeIn as ReviewGradeIn
from .review import ReviewGradeOut as ReviewGradeOut
from .review import ReviewItemOut as ReviewItemOut
from .review import ReviewMode as ReviewMode
from .review import ReviewTargetOut as ReviewTargetOut
from .review import ReviewTodayOut as ReviewTodayOut
from .review import ShelveOut as ShelveOut
from .review import SuggestedPageOut as SuggestedPageOut
from .review import WrongChoice as WrongChoice
from .settings import CatalogOut as CatalogOut
from .settings import CellBeliefOut as CellBeliefOut
from .settings import DeclareIn as DeclareIn
from .settings import DeclareOut as DeclareOut
from .settings import EngineOut as EngineOut
from .settings import EngineParamOut as EngineParamOut
from .settings import EnginePromptOut as EnginePromptOut
from .settings import KConceptOut as KConceptOut
from .settings import KGridOut as KGridOut
from .settings import NoteOut as NoteOut
from .settings import PageCardOut as PageCardOut
from .settings import PromptIn as PromptIn
from .settings import PromptStepOut as PromptStepOut
from .settings import SettingsIO as SettingsIO
from .settings import SettingsPatch as SettingsPatch
from .settings import ShelfOut as ShelfOut
from .sources import ExamAnswerIn as ExamAnswerIn
from .sources import ExamItemOut as ExamItemOut
from .sources import ExamSelfIn as ExamSelfIn
from .sources import ExamSelfOut as ExamSelfOut
from .sources import ExamSummaryOut as ExamSummaryOut
from .sources import GoalSourceOut as GoalSourceOut
from .sources import PageExamOut as PageExamOut
