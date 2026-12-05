import { useCallback, useEffect, useMemo, useState } from 'react';
import { ExternalLink, List, PlugZap } from 'lucide-react';
import toast from 'react-hot-toast';
import { cloudApi } from '../shared/api/cloud.api';
import type { CloudOverview, CloudProvider, CloudProviderUpdate } from '../shared/api/cloud.api';
import { apiErrorMessage } from '../shared/api/errors';
import { refreshModelStatus } from '../shared/hooks/useModelStatus';
import { useAuth } from '../shared/providers/AuthContext';
import { useConfirm } from '../shared/providers/ConfirmContext';
import { Alert, Badge, Button, Checkbox, ErrorState, Field, Input, Panel, Select, Skeleton } from '../shared/ui';
import './CloudModels.css';

/** Значение пункта «Другая модель…» в списке моделей */
const CUSTOM_MODEL = '__custom__';

interface Draft {
  apiKey: string;
  baseUrl: string;
  model: string;
}

/** Провайдер, открытый по умолчанию: включённый, затем настроенный, затем подписка Claude, если программа есть */
function initialProvider(data: CloudOverview): string {
  const ps = data.providers;
  return (
    data.active_provider ??
    ps.find((p) => p.kind !== 'cli' && p.has_key)?.id ??
    ps.find((p) => p.kind === 'cli' && p.installed)?.id ??
    ps[0]?.id ??
    ''
  );
}

/** Облачные модели: тумблер с предупреждением, подключение по подписке или API-ключу */
export default function CloudModels() {
  const { isAdmin } = useAuth();
  const confirm = useConfirm();
  const [data, setData] = useState<CloudOverview | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [selected, setSelected] = useState('');
  const [draft, setDraft] = useState<Draft>({ apiKey: '', baseUrl: '', model: '' });
  const [models, setModels] = useState<string[]>([]);
  // «Другая модель…» — ввести название вручную вместо выбора из списка
  const [customModel, setCustomModel] = useState(false);
  const [busy, setBusy] = useState<'save' | 'test' | 'models' | 'toggle' | null>(null);

  const provider = useMemo(() => data?.providers.find((p) => p.id === selected), [data, selected]);
  const active = useMemo(() => data?.providers.find((p) => p.active), [data]);

  const apply = useCallback((next: CloudOverview, keepSelection = true) => {
    setData(next);
    setSelected((cur) => (keepSelection && cur ? cur : initialProvider(next)));
  }, []);

  const load = useCallback(async () => {
    try {
      apply(await cloudApi.overview(), false);
      setLoadError(false);
    } catch {
      setLoadError(true);
    }
  }, [apply]);

  useEffect(() => {
    load();
  }, [load]);

  // Другой провайдер или сохранённые значения — свежий черновик; список моделей — свой у каждого провайдера
  const savedBaseUrl = provider?.base_url ?? '';
  const savedModel = provider?.model ?? '';
  useEffect(() => {
    setDraft({ apiKey: '', baseUrl: savedBaseUrl, model: savedModel });
  }, [selected, savedBaseUrl, savedModel]);
  useEffect(() => {
    setModels([]);
    setCustomModel(false);
  }, [selected]);

  const dirty =
    !!provider &&
    (draft.apiKey.trim() !== '' || draft.baseUrl.trim() !== provider.base_url || draft.model.trim() !== provider.model);

  /** Сохранить черновик; возвращает свежее состояние или null при ошибке */
  const save = async (): Promise<CloudOverview | null> => {
    if (!provider) return null;
    const payload: CloudProviderUpdate = {};
    if (draft.apiKey.trim()) payload.api_key = draft.apiKey.trim();
    if (draft.baseUrl.trim() !== provider.base_url) payload.base_url = draft.baseUrl.trim();
    if (draft.model.trim() !== provider.model) payload.model = draft.model.trim();
    try {
      const next = await cloudApi.update(provider.id, payload);
      apply(next);
      setDraft((d) => ({ ...d, apiKey: '' }));
      return next;
    } catch (e) {
      toast.error(apiErrorMessage(e, 'Не удалось сохранить настройки'));
      return null;
    }
  };

  const onSave = async () => {
    setBusy('save');
    if (await save()) {
      toast.success('Настройки провайдера сохранены');
      refreshModelStatus();
    }
    setBusy(null);
  };

  const onTest = async () => {
    if (!provider) return;
    setBusy('test');
    try {
      if (dirty && !(await save())) return;
      const res = await cloudApi.test(provider.id);
      if (res.ok) toast.success(`${res.model} отвечает · ${res.latency_s} с`);
      else toast.error(res.error || 'Провайдер не ответил');
    } catch (e) {
      toast.error(apiErrorMessage(e, 'Не удалось проверить подключение'));
    } finally {
      setBusy(null);
    }
  };

  const onLoadModels = async () => {
    if (!provider) return;
    setBusy('models');
    try {
      if (dirty && !(await save())) return;
      const list = await cloudApi.models(provider.id);
      setModels(list);
      if (list.length === 0) toast('Провайдер не вернул список — введите название модели вручную');
      else toast.success(`Моделей: ${list.length}. Выберите в поле «Модель»`);
    } catch (e) {
      toast.error(apiErrorMessage(e, 'Не удалось получить список моделей'));
    } finally {
      setBusy(null);
    }
  };

  /** Выбор из списка. У подписки других полей нет, поэтому модель сохраняется сразу */
  const onPickModel = async (value: string) => {
    if (!provider) return;
    if (value === CUSTOM_MODEL) {
      setCustomModel(true);
      return;
    }
    setDraft((d) => ({ ...d, model: value }));
    if (provider.kind !== 'cli') return;
    setBusy('save');
    try {
      apply(await cloudApi.update(provider.id, { model: value }));
      toast.success(value ? `Модель: ${value}` : 'Модель по умолчанию в программе');
      refreshModelStatus();
    } catch (e) {
      toast.error(apiErrorMessage(e, 'Не удалось сменить модель'));
      setDraft((d) => ({ ...d, model: provider.model }));
    } finally {
      setBusy(null);
    }
  };

  /** Включить облако на выбранном провайдере — только после явного согласия */
  const enable = async (target: CloudProvider) => {
    if (!data) return;
    let fresh = target;
    if (dirty && target.id === provider?.id) {
      const next = await save();
      if (!next) return;
      fresh = next.providers.find((p) => p.id === target.id) ?? target;
    }
    if (fresh.problem) {
      toast.error(`${fresh.title}: ${fresh.problem}`);
      return;
    }
    const sent = data.data_sent.map((s) => `• ${s}`).join('\n');
    const ok = await confirm(
      `Вопросы будут обрабатываться моделью «${fresh.title}» на серверах провайдера, а не на этом компьютере.\n\n` +
        `Провайдер получит:\n${sent}\n\n` +
        'Как данные хранятся и используются, определяют условия провайдера. Выключить облако можно в любой момент — ассистент вернётся к локальной модели.',
      'Отправлять данные в облако?',
      { confirmLabel: 'Включить облако', tone: 'default' },
    );
    if (!ok) return;
    setBusy('toggle');
    try {
      apply(await cloudApi.enable(fresh.id));
      toast.success(`Ассистент работает через ${fresh.title}`);
      refreshModelStatus();
    } catch (e) {
      toast.error(apiErrorMessage(e, 'Не удалось включить облако'));
    } finally {
      setBusy(null);
    }
  };

  const disable = async () => {
    setBusy('toggle');
    try {
      apply(await cloudApi.disable());
      toast.success('Ассистент снова работает только на этом компьютере');
      refreshModelStatus();
    } catch (e) {
      toast.error(apiErrorMessage(e, 'Не удалось выключить облако'));
    } finally {
      setBusy(null);
    }
  };

  const onToggle = (on: boolean) => {
    if (on && provider) enable(provider);
    else if (!on) disable();
  };

  const panelProps = {
    title: 'Облачные модели',
    description: 'По умолчанию ассистент работает только на этом компьютере. Облачная модель обычно отвечает точнее и быстрее, но вопросы и данные уходят провайдеру.',
  };

  if (loadError && !data) {
    return (
      <Panel {...panelProps}>
        <ErrorState compact title="Не удалось получить список провайдеров" onRetry={load} />
      </Panel>
    );
  }
  if (!data || !provider) {
    return (
      <Panel {...panelProps}>
        <div className="cloud__loading" aria-busy="true">
          <Skeleton width="50%" />
          <Skeleton height={36} />
          <Skeleton height={36} />
        </div>
      </Panel>
    );
  }

  const subscriptions = data.providers.filter((p) => p.kind === 'cli');
  const keyed = data.providers.filter((p) => p.kind !== 'cli');
  const optionLabel = (p: CloudProvider) => {
    if (p.active) return `${p.title} — используется`;
    if (p.kind === 'cli') return `${p.title}${p.installed ? '' : ' — не установлена'}`;
    return `${p.title}${p.has_key ? ' — ключ сохранён' : ''}`;
  };
  const canEdit = isAdmin;
  const isCli = provider.kind === 'cli';
  // Список: загруженный у провайдера по кнопке «Список», иначе варианты из каталога (подписки)
  const choices = models.length ? models : provider.models;
  const modelOptions = draft.model && !choices.includes(draft.model) ? [draft.model, ...choices] : choices;
  const pickModel = choices.length > 0 && !customModel;
  // Пустое значение сервер заменяет моделью по умолчанию: отдельный пункт нужен, только если её нет
  const emptyLabel = provider.default_model ? null : isCli ? 'По умолчанию в программе' : 'Выберите модель';

  const toggle = (
    <Checkbox
      variant="switch"
      label="Облако"
      checked={data.enabled}
      disabled={!canEdit || busy === 'toggle'}
      onChange={onToggle}
    />
  );

  return (
    <Panel {...panelProps} actions={toggle}>
      <div className="cloud">
        {data.enabled && active ? (
          <Alert tone="accent" title={`Вопросы обрабатываются в облаке: ${active.title}${active.model ? ` · ${active.model}` : ''}`}>
            Провайдер получает {data.data_sent.join('; ')}. Выключите тумблер, чтобы вернуться к локальной модели.
          </Alert>
        ) : (
          <p className="cloud__note">Облако выключено — данные не покидают этот компьютер. Настройте провайдера и включите тумблер.</p>
        )}

        <Field label="Провайдер">
          {(id) => (
            <Select id={id} value={selected} onChange={(e) => setSelected(e.target.value)}>
              <optgroup label="По подписке (программа провайдера на этом компьютере)">
                {subscriptions.map((p) => (
                  <option key={p.id} value={p.id}>
                    {optionLabel(p)}
                  </option>
                ))}
              </optgroup>
              <optgroup label="По API-ключу">
                {keyed.map((p) => (
                  <option key={p.id} value={p.id}>
                    {optionLabel(p)}
                  </option>
                ))}
              </optgroup>
            </Select>
          )}
        </Field>

        <div className="cloud__provider">
          <div className="cloud__head">
            <span className="cloud__title">{provider.title}</span>
            {provider.active && <Badge tone="accent">Используется</Badge>}
            {isCli && (provider.installed ? <Badge tone="positive">Программа найдена</Badge> : <Badge tone="negative">Не установлена</Badge>)}
            {!isCli && provider.has_key && <Badge>Ключ {provider.key_hint}</Badge>}
          </div>
          {provider.note && <p className="cloud__desc">{provider.note}</p>}
          {isCli && !provider.installed && provider.install_hint && (
            <p className="cloud__desc">
              Установите и войдите в аккаунт: <code className="cloud__code">{provider.install_hint}</code>
            </p>
          )}

          <div className="cloud__fields">
            {!isCli && (
              <Field
                label="API-ключ"
                hint={
                  provider.key_url ? (
                    <a className="cloud__link" href={provider.key_url} target="_blank" rel="noreferrer">
                      Где взять ключ <ExternalLink aria-hidden="true" />
                    </a>
                  ) : undefined
                }
              >
                {(id, describedBy) => (
                  <Input
                    id={id}
                    aria-describedby={describedBy}
                    type="password"
                    autoComplete="off"
                    spellCheck={false}
                    disabled={!canEdit}
                    placeholder={provider.has_key ? `Сохранён ${provider.key_hint} — введите новый, чтобы заменить` : 'Вставьте ключ'}
                    value={draft.apiKey}
                    onChange={(e) => setDraft((d) => ({ ...d, apiKey: e.target.value }))}
                  />
                )}
              </Field>
            )}

            <Field
              label="Модель"
              hint={isCli && !pickModel ? 'Можно оставить пустым — возьмётся модель по умолчанию в программе' : undefined}
            >
              {(id, describedBy) => (
                <div className="cloud__row">
                  {pickModel ? (
                    <Select
                      id={id}
                      className="cloud__model"
                      aria-describedby={describedBy}
                      disabled={!canEdit || busy === 'save'}
                      value={draft.model}
                      onChange={(e) => onPickModel(e.target.value)}
                    >
                      {emptyLabel && <option value="">{emptyLabel}</option>}
                      {modelOptions.map((m) => (
                        <option key={m} value={m}>
                          {m}
                        </option>
                      ))}
                      <option value={CUSTOM_MODEL}>Другая модель…</option>
                    </Select>
                  ) : (
                    <Input
                      id={id}
                      className="cloud__model"
                      aria-describedby={describedBy}
                      spellCheck={false}
                      disabled={!canEdit}
                      placeholder={provider.default_model || (isCli ? 'по умолчанию' : 'Название модели')}
                      value={draft.model}
                      onChange={(e) => setDraft((d) => ({ ...d, model: e.target.value }))}
                    />
                  )}
                  {customModel && choices.length > 0 && (
                    <Button size="sm" variant="ghost" icon={<List />} onClick={() => setCustomModel(false)}>
                      Из списка
                    </Button>
                  )}
                  {!isCli && canEdit && (
                    <Button
                      size="sm"
                      variant="ghost"
                      icon={<List />}
                      loading={busy === 'models'}
                      disabled={busy !== null || (!provider.has_key && !draft.apiKey.trim())}
                      onClick={onLoadModels}
                    >
                      Список
                    </Button>
                  )}
                </div>
              )}
            </Field>

            {!isCli && (
              <Field label="Адрес сервера (Base URL)" hint={provider.id === 'custom' ? 'Например, http://127.0.0.1:1234/v1' : undefined}>
                {(id, describedBy) => (
                  <Input
                    id={id}
                    aria-describedby={describedBy}
                    spellCheck={false}
                    disabled={!canEdit}
                    placeholder={provider.default_base_url || 'https://…/v1'}
                    value={draft.baseUrl}
                    onChange={(e) => setDraft((d) => ({ ...d, baseUrl: e.target.value }))}
                  />
                )}
              </Field>
            )}
          </div>

          {canEdit && (
            <div className="cloud__actions">
              {(!isCli || dirty) && (
                <Button size="sm" variant="secondary" loading={busy === 'save'} disabled={!dirty || busy !== null} onClick={onSave}>
                  Сохранить
                </Button>
              )}
              <Button
                size="sm"
                variant="ghost"
                icon={<PlugZap />}
                loading={busy === 'test'}
                disabled={busy !== null || (isCli ? !provider.installed : !provider.has_key && !draft.apiKey.trim())}
                onClick={onTest}
              >
                Проверить
              </Button>
              {data.enabled && !provider.active && (
                <Button size="sm" variant="primary" disabled={busy !== null} onClick={() => enable(provider)}>
                  Переключить облако на {provider.title}
                </Button>
              )}
              {!isCli && provider.has_key && (
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy !== null}
                  onClick={async () => {
                    setBusy('save');
                    try {
                      apply(await cloudApi.update(provider.id, { api_key: '' }));
                      toast.success('Ключ удалён');
                      refreshModelStatus();
                    } catch (e) {
                      toast.error(apiErrorMessage(e, 'Не удалось удалить ключ'));
                    } finally {
                      setBusy(null);
                    }
                  }}
                >
                  Удалить ключ
                </Button>
              )}
            </div>
          )}
          {!isAdmin && <p className="cloud__note">Подключать провайдеров и включать облако может администратор.</p>}
        </div>
      </div>
    </Panel>
  );
}
