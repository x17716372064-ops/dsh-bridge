/** Error codes shared by the bridge model and session adapters. */
export class BridgeError extends Error {
  constructor(
    readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = 'BridgeError';
  }
}

/** A request body or action argument does not match the bridge contract. */
export class InvalidRequestError extends BridgeError {
  constructor(message: string) {
    super('INVALID_REQUEST', message);
    this.name = 'InvalidRequestError';
  }
}

/** The requested model id is not in DSH's current native catalog. */
export class ModelNotFoundError extends BridgeError {
  constructor(model: string) {
    super('MODEL_NOT_FOUND', `Model "${model}" is not available in DSH`);
    this.name = 'ModelNotFoundError';
  }
}

/** The same model id exists under more than one provider; a provider is required. */
export class ModelAmbiguousError extends BridgeError {
  constructor(model: string) {
    super('MODEL_AMBIGUOUS', `Model "${model}" is available from more than one provider; specify a provider`);
    this.name = 'ModelAmbiguousError';
  }
}

/** The model exists, but the requested reasoning effort is not one of its choices. */
export class ReasoningEffortNotSupportedError extends BridgeError {
  constructor(model: string, effort: string) {
    super('REASONING_EFFORT_NOT_SUPPORTED', `Model "${model}" does not offer reasoning effort "${effort}"`);
    this.name = 'ReasoningEffortNotSupportedError';
  }
}
