import apiClient from './client';

export interface CloudProvider {
  id: string;
  title: string;
  /** cli — подписка через программу провайдера, anthropic / openai — по API-ключу */
  kind: 'cli' | 'anthropic' | 'openai';
  base_url: string;
  default_base_url: string;
  model: string;
  default_model: string;
  /** Модели на выбор, когда провайдер сам список не отдаёт (подписки) */
  models: string[];
  has_key: boolean;
  /** «…1234» — сам ключ сервер не отдаёт */
  key_hint: string | null;
  key_url: string | null;
  note: string | null;
  /** Почему провайдер нельзя включить; null — можно */
  problem: string | null;
  active: boolean;
  installed?: boolean;
  install_hint?: string;
}

export interface CloudOverview {
  enabled: boolean;
  active_provider: string | null;
  /** Что уходит провайдеру — для предупреждения */
  data_sent: string[];
  providers: CloudProvider[];
}

export interface CloudProviderUpdate {
  /** undefined — не менять, '' — удалить ключ */
  api_key?: string;
  base_url?: string;
  model?: string;
}

export interface CloudTestResult {
  ok: boolean;
  error?: string;
  latency_s?: number;
  reply?: string;
  model?: string;
}

export const cloudApi = {
  overview: async (): Promise<CloudOverview> => (await apiClient.get('/ai/cloud')).data,
  update: async (id: string, payload: CloudProviderUpdate): Promise<CloudOverview> =>
    (await apiClient.put(`/ai/cloud/providers/${id}`, payload)).data,
  enable: async (provider: string): Promise<CloudOverview> =>
    (await apiClient.post('/ai/cloud/enable', { provider, consent: true })).data,
  disable: async (): Promise<CloudOverview> => (await apiClient.post('/ai/cloud/disable')).data,
  test: async (id: string): Promise<CloudTestResult> => (await apiClient.post(`/ai/cloud/providers/${id}/test`)).data,
  models: async (id: string): Promise<string[]> => (await apiClient.get(`/ai/cloud/providers/${id}/models`)).data.models,
};
