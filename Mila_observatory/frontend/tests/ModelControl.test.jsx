import React from 'react';
import { act, create } from 'react-test-renderer';
import { afterEach, expect, it, vi } from 'vitest';
import ModelControl from '../src/pages/ModelControl';
import * as api from '../src/api/client';

vi.mock('../src/api/client');

let view;
afterEach(() => {
  act(() => view?.unmount());
  vi.resetAllMocks();
});

const config = {
  main: { model: 'default-model', api_base: 'http://default.invalid/v1', temperature: 0.3 },
  night: {}, media: { analyzers: [] }, decision: {}, saved_models: [],
};
const entry = { id: 'alpha', model: 'org/alpha', api_base: 'http://model-host:8080/v1' };

function clickButton(label) {
  const button = view.root.findAllByType('button').find(node =>
    node.props.children === label || node.findAllByType('strong').some(title => title.props.children === label));
  act(() => button.props.onClick());
}

function field(form, label, type) {
  return form.findAllByType('label').find(node =>
    node.props.children[0].props.children === label).findByType(type);
}

const dialogForm = () => view.root.findByType('dialog').findByType('form');
const change = (input, value) => act(() => input.props.onChange({ target: { value } }));
const submit = () => act(async () => dialogForm().props.onSubmit({ preventDefault() {} }));

it('adds a saved connection and applies both values only when the role form is saved', async () => {
  const withSaved = { ...config, saved_models: [entry] };
  api.getModelConfig.mockResolvedValue(config);
  api.saveModelConnection.mockResolvedValue(withSaved);
  api.updateModelSettings.mockResolvedValue({ ...withSaved, main: entry });
  await act(async () => { view = create(<ModelControl />); });

  clickButton('Добавить свою модель');
  change(field(dialogForm(), 'Идентификатор модели', 'input'), entry.model);
  change(field(dialogForm(), 'Адрес API', 'input'), entry.api_base);
  await submit();
  const { model, api_base } = entry;
  expect(api.saveModelConnection).toHaveBeenCalledWith(undefined, { model, api_base });

  clickButton('Основная модель');
  change(field(dialogForm(), 'Сохранённая модель', 'select'), entry.id);
  expect(field(dialogForm(), 'Модель', 'input').props.value).toBe(model);
  expect(field(dialogForm(), 'Адрес API', 'input').props.value).toBe(api_base);
  expect(api.updateModelSettings).not.toHaveBeenCalled();
  await submit();
  expect(api.updateModelSettings).toHaveBeenCalledWith('main', expect.objectContaining({
    model, api_base, temperature: 0.3,
  }));
});

it('fills the connection of a new media analyzer while keeping media assignments in the role form', async () => {
  const withSaved = { ...config, saved_models: [entry] };
  api.getModelConfig.mockResolvedValue(withSaved);
  api.saveMediaAnalyzer.mockResolvedValue(withSaved);
  await act(async () => { view = create(<ModelControl />); });

  clickButton('Медиа-модель');
  clickButton('Добавить модель');
  change(field(dialogForm(), 'Сохранённая модель', 'select'), entry.id);
  const [photo] = dialogForm().findAllByProps({ role: 'switch' });
  act(() => photo.props.onChange({ target: { checked: true } }));
  await submit();
  expect(api.saveMediaAnalyzer).toHaveBeenCalledWith(undefined, expect.objectContaining({
    model: entry.model, api_base: entry.api_base, kinds: ['photo'],
  }));
});
