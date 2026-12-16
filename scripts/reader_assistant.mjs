import {
  clampWindowBox,
  startFloatingGesture,
} from "../packages/assistant-runtime/src/floating.ts";
import {
  answerModelCandidates,
  answerModelRestriction,
  preferredAnswerModels,
} from "../apps/web/src/modelChoices.ts";
import {
  DetachedAssistantWindow,
  DocumentAssistantFrame,
} from "../packages/assistant-runtime/src/detached.ts";

import { moduleKnowledge } from "../apps/studio/src/bindingModuleTree.ts";
import { createMarkerMatcher } from "../packages/assistant-runtime/src/controlMarkers.ts";

globalThis.VKSAssistant = Object.freeze({
  createMarkerMatcher, moduleKnowledge,
  markerSource: __VKS_MARKER_SOURCE__,
  clampWindowBox,
  startFloatingGesture,
  preferredAnswerModels,
  answerModelCandidates,
  answerModelRestriction,
  DetachedAssistantWindow,
  DocumentAssistantFrame,
});
