import test from 'node:test';
import assert from 'node:assert/strict';
import {
  BridgeModelAdapter,
  type DshModelCatalogLike,
  type DshModelControllerLike,
} from '../src/model-adapter.js';
import {
  BridgeError,
  ModelAmbiguousError,
  ModelNotFoundError,
  ReasoningEffortNotSupportedError,
} from '../src/errors.js';
import { FakeDshController } from './fake-controller.js';

test('model adapter: exposes only sanitized catalog metadata', async () => {
  const fake = new FakeDshController();
  const adapter = new BridgeModelAdapter(fake);
  assert.deepEqual(await adapter.listModels(), [
    {
      id: 'model-a',
      name: 'Alpha',
      provider: 'main',
      provider_name: 'Main Provider',
      reasoning_efforts: [
        { id: 'low', name: 'Low' },
        { id: 'high', name: 'High' },
      ],
      default_reasoning_effort: 'high',
      is_default: true,
    },
    {
      id: 'model-b',
      name: 'Beta',
      provider: 'main',
      provider_name: 'Main Provider',
      reasoning_efforts: [],
      default_reasoning_effort: null,
      is_default: false,
    },
    {
      id: 'model-c',
      name: 'Gamma',
      provider: 'alt',
      provider_name: 'Alt Provider',
      reasoning_efforts: [],
      default_reasoning_effort: null,
      is_default: false,
    },
  ]);
});

test('model adapter: discards model descriptions, badges and catalog diagnostics', async () => {
  const rawCatalog = {
    default: { provider: 'vendor', model: 'model-one' },
    groups: [
      {
        id: 'vendor',
        name: 'Vendor',
        models: [
          {
            id: 'model-one',
            name: 'Model One',
            description: 'internal description',
            badge: 'experimental',
            reasoning: {
              efforts: [{ id: 'deep', name: 'Deep', description: 'deeper thinking' }],
              defaultEffort: 'deep',
            },
          },
        ],
      },
    ],
    failures: [{ message: 'private credential path' }],
    routableProviders: ['vendor'],
  };
  const controller: DshModelControllerLike = {
    catalog: async () => rawCatalog as unknown as DshModelCatalogLike,
  };
  const models = await new BridgeModelAdapter(controller).listModels();
  assert.deepEqual(models, [
    {
      id: 'model-one',
      name: 'Model One',
      provider: 'vendor',
      provider_name: 'Vendor',
      reasoning_efforts: [{ id: 'deep', name: 'Deep', description: 'deeper thinking' }],
      default_reasoning_effort: 'deep',
      is_default: true,
    },
  ]);
  const serialized = JSON.stringify(models);
  assert.equal(serialized.includes('internal description'), false);
  assert.equal(serialized.includes('experimental'), false);
  assert.equal(serialized.includes('credential'), false);
});

test('model adapter: resolves a model and its reasoning effort from the live catalog', async () => {
  const fake = new FakeDshController();
  const adapter = new BridgeModelAdapter(fake);
  assert.deepEqual(await adapter.resolveSelection({ model: 'model-a', reasoning_effort: 'low' }), {
    provider: 'main',
    model: 'model-a',
    reasoningEffort: 'low',
  });
  await assert.rejects(
    () => adapter.resolveSelection({ model: 'invented' }),
    (error: unknown) => error instanceof ModelNotFoundError && error.code === 'MODEL_NOT_FOUND',
  );
  await assert.rejects(
    () => adapter.resolveSelection({ model: 'model-a', reasoning_effort: 'impossible' }),
    (error: unknown) =>
      error instanceof ReasoningEffortNotSupportedError && error.code === 'REASONING_EFFORT_NOT_SUPPORTED',
  );
});

test('model adapter: disambiguates by provider and rejects an ambiguous bare duplicate', async () => {
  const fake = new FakeDshController();
  fake.modelCatalog = {
    ...fake.modelCatalog,
    groups: [
      ...fake.modelCatalog.groups,
      { id: 'copy', name: 'Copy Provider', models: [{ id: 'model-b', name: 'Beta copy' }] },
    ],
  };
  const adapter = new BridgeModelAdapter(fake);
  await assert.rejects(
    () => adapter.resolveSelection({ model: 'model-b' }),
    (error: unknown) => error instanceof ModelAmbiguousError && error.code === 'MODEL_AMBIGUOUS',
  );
  assert.deepEqual(await adapter.resolveSelection({ model: 'model-b', provider: 'copy' }), {
    provider: 'copy',
    model: 'model-b',
  });
  assert.equal((await adapter.listModels()).length, 4);
});

test('model adapter: catalog failures are explicit and never remembered as a model list', async () => {
  let attempts = 0;
  const controller: DshModelControllerLike = {
    catalog: async () => {
      attempts += 1;
      throw new Error('catalog unavailable');
    },
  };
  const adapter = new BridgeModelAdapter(controller);
  for (let attempt = 0; attempt < 2; attempt += 1) {
    await assert.rejects(
      () => adapter.listModels(),
      (error: unknown) => error instanceof BridgeError && error.code === 'MODEL_CATALOG_UNAVAILABLE',
    );
  }
  assert.equal(attempts, 2);
});
