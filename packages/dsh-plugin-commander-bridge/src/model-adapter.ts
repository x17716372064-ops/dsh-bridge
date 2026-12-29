import {
  BridgeError,
  ModelAmbiguousError,
  ModelNotFoundError,
  ReasoningEffortNotSupportedError,
} from './errors.js';

// Structural subset of the DSH `modelController` Cordis remote service. The
// catalog is the only model source: this bridge never invents model ids and
// never reads credentials.

export interface DshModelReasoningEffortLike {
  readonly id: string;
  readonly name: string;
  readonly description?: string;
}

export interface DshModelReasoningLike {
  readonly efforts: readonly DshModelReasoningEffortLike[];
  readonly defaultEffort?: string;
}

export interface DshModelCatalogModelLike {
  readonly id: string;
  readonly name: string;
  readonly reasoning?: DshModelReasoningLike;
}

export interface DshModelProviderGroupLike {
  readonly id: string;
  readonly name: string;
  readonly models: readonly DshModelCatalogModelLike[];
}

export interface DshModelSelectionLike {
  readonly provider: string;
  readonly model: string;
  readonly reasoningEffort?: string;
}

export interface DshModelCatalogLike {
  readonly default?: DshModelSelectionLike;
  readonly groups: readonly DshModelProviderGroupLike[];
}

export interface DshModelControllerLike {
  catalog(): Promise<DshModelCatalogLike>;
}

/** Desensitized reasoning metadata exposed by the bridge. */
export interface BridgeReasoningEffort {
  readonly id: string;
  readonly name: string;
  readonly description?: string;
}

/** Desensitized model metadata exposed by the bridge. */
export interface BridgeModelInfo {
  readonly id: string;
  readonly name: string;
  readonly provider: string;
  readonly provider_name: string;
  readonly reasoning_efforts: readonly BridgeReasoningEffort[];
  readonly default_reasoning_effort: string | null;
  readonly is_default: boolean;
}

/** Caller-supplied model choice. Provider is an optional disambiguator. */
export interface ModelSelectionInput {
  readonly model: string;
  readonly provider?: string;
  readonly reasoning_effort?: string;
}

/** Validated selection in DSH's own camelCase wire shape. */
export interface ResolvedModelSelection {
  readonly provider: string;
  readonly model: string;
  readonly reasoningEffort?: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value !== '';
}

function readReasoning(value: unknown): DshModelReasoningLike | undefined {
  if (!isRecord(value) || !Array.isArray(value.efforts)) return undefined;
  const efforts: DshModelReasoningEffortLike[] = [];
  for (const item of value.efforts) {
    if (!isRecord(item) || !isNonEmptyString(item.id)) continue;
    const name = isNonEmptyString(item.name) ? item.name : item.id;
    const description = isNonEmptyString(item.description) ? item.description : undefined;
    efforts.push({
      id: item.id,
      name,
      ...(description === undefined ? {} : { description }),
    });
  }
  if (efforts.length === 0) return undefined;
  const defaultEffort = isNonEmptyString(value.defaultEffort) ? value.defaultEffort : undefined;
  return { efforts, ...(defaultEffort === undefined ? {} : { defaultEffort }) };
}

function readSelection(value: unknown): DshModelSelectionLike | undefined {
  if (!isRecord(value)) return undefined;
  if (!isNonEmptyString(value.provider) || !isNonEmptyString(value.model)) return undefined;
  const reasoningEffort = isNonEmptyString(value.reasoningEffort) ? value.reasoningEffort : undefined;
  return {
    provider: value.provider,
    model: value.model,
    ...(reasoningEffort === undefined ? {} : { reasoningEffort }),
  };
}

/**
 * Reads DSH's native model catalog and validates requested model routes.
 * Only model ids, display names, provider names and reasoning choices leave
 * this module; descriptions, badges, failures and any other catalog fields are
 * deliberately discarded.
 */
export class BridgeModelAdapter {
  constructor(private readonly controller: DshModelControllerLike) {}

  async listModels(): Promise<readonly BridgeModelInfo[]> {
    let catalog: unknown;
    try {
      catalog = await this.controller.catalog();
    } catch (error: unknown) {
      const message = error instanceof Error ? error.message : String(error);
      throw new BridgeError('MODEL_CATALOG_UNAVAILABLE', `Could not read the DSH model catalog: ${message}`);
    }
    if (!isRecord(catalog) || !Array.isArray(catalog.groups)) {
      throw new BridgeError('MODEL_CATALOG_UNAVAILABLE', 'DSH returned an invalid model catalog');
    }

    const defaultSelection = readSelection(catalog.default);
    const models: BridgeModelInfo[] = [];
    for (const rawGroup of catalog.groups) {
      if (!isRecord(rawGroup) || !isNonEmptyString(rawGroup.id) || !Array.isArray(rawGroup.models)) {
        throw new BridgeError('MODEL_CATALOG_UNAVAILABLE', 'DSH returned an invalid model catalog group');
      }
      const provider = rawGroup.id;
      const providerName = isNonEmptyString(rawGroup.name) ? rawGroup.name : provider;
      for (const rawModel of rawGroup.models) {
        if (!isRecord(rawModel) || !isNonEmptyString(rawModel.id)) {
          throw new BridgeError('MODEL_CATALOG_UNAVAILABLE', 'DSH returned an invalid model entry');
        }
        const reasoning = readReasoning(rawModel.reasoning);
        const efforts: BridgeReasoningEffort[] = (reasoning?.efforts ?? []).map((effort) => ({
          id: effort.id,
          name: effort.name,
          ...(effort.description === undefined ? {} : { description: effort.description }),
        }));
        const defaultEffort =
          reasoning?.defaultEffort !== undefined && efforts.some((effort) => effort.id === reasoning.defaultEffort)
            ? reasoning.defaultEffort
            : null;
        models.push({
          id: rawModel.id,
          name: isNonEmptyString(rawModel.name) ? rawModel.name : rawModel.id,
          provider,
          provider_name: providerName,
          reasoning_efforts: efforts,
          default_reasoning_effort: defaultEffort,
          is_default: defaultSelection?.provider === provider && defaultSelection.model === rawModel.id,
        });
      }
    }
    return models;
  }

  /**
   * Resolve a model choice against the same catalog returned by listModels().
   * Omission of provider is accepted only when the model id is unambiguous.
   */
  async resolveSelection(input: ModelSelectionInput): Promise<ResolvedModelSelection> {
    const models = await this.listModels();
    const candidates = models.filter(
      (model) => model.id === input.model && (input.provider === undefined || model.provider === input.provider),
    );
    if (candidates.length === 0) throw new ModelNotFoundError(input.model);

    let selected: BridgeModelInfo | undefined;
    if (candidates.length === 1) {
      selected = candidates[0];
    } else {
      const defaults = candidates.filter((model) => model.is_default);
      if (defaults.length === 1) selected = defaults[0];
      else throw new ModelAmbiguousError(input.model);
    }
    if (selected === undefined) throw new ModelNotFoundError(input.model);

    if (input.reasoning_effort !== undefined) {
      if (!selected.reasoning_efforts.some((effort) => effort.id === input.reasoning_effort)) {
        throw new ReasoningEffortNotSupportedError(selected.id, input.reasoning_effort);
      }
    }
    return {
      provider: selected.provider,
      model: selected.id,
      ...(input.reasoning_effort === undefined ? {} : { reasoningEffort: input.reasoning_effort }),
    };
  }
}

/** Runtime capability check for the Cordis `modelController` service. */
export function isDshModelControllerLike(value: unknown): value is DshModelControllerLike {
  return isRecord(value) && typeof value.catalog === 'function';
}

/** Extract a DSH model selection from its wire projection view. */
export function readModelSelectionProjection(value: unknown): DshModelSelectionLike | undefined {
  if (!isRecord(value)) return undefined;
  return readSelection(value.next) ?? readSelection(value.lastUsed);
}
