import { useEffect, useRef, useState } from 'react';
import {
  changeChatGPTAccount, ChatGPTModel, ChatGPTStatus, completeChatGPTLogin,
  getChatGPTModels, getChatGPTStatus, startChatGPTLogin,
} from '../api/client';
import Modal from '../components/Modal';

export function UsageLink() {
  return <a href="https://chatgpt.com/settings/usage" target="_blank" rel="noreferrer">Управление лимитами ↗</a>;
}

const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);

export function useChatGPT() {
  const [status, setStatus] = useState<ChatGPTStatus>();
  const [models, setModels] = useState<ChatGPTModel[]>([]);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const account = status?.accounts.find(row => row.id === status.active);
  const pending = status?.pending;
  const syncing = useRef(0);

  async function sync() {
    const version = ++syncing.current;
    try {
      const current = await getChatGPTStatus();
      if (version === syncing.current) setStatus(current);
    } catch (e) {
      if (version === syncing.current) setError(errorText(e));
    }
  }

  useEffect(() => {
    if (busy) return;
    void sync();
    const timer = setInterval(sync, pending ? 1800 : 30000);
    return () => { ++syncing.current; clearInterval(timer); };
  }, [pending, busy]);

  useEffect(() => {
    setModels([]);
    if (!account?.enabled || pending) return;
    let active = true;
    setError('');
    getChatGPTModels().then(rows => {
      if (!active) return;
      setModels(rows);
      if (!rows.length) setError('Для выбранного аккаунта нет доступных моделей.');
    }).catch(e => { if (active) setError(errorText(e)); });
    return () => { active = false; };
  }, [account?.id, account?.enabled, refresh, pending]);

  async function perform(action: () => Promise<ChatGPTStatus | void>) {
    setBusy(true);
    setError('');
    try {
      const current = await action();
      if (current) setStatus(current);
      else await sync();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  return { status, models, account, pending, busy, error, perform, sync,
    reload: () => setRefresh(n => n + 1) };
}

export function ChatGPTPanel({ plan }: { plan: ReturnType<typeof useChatGPT> }) {
  const { status, account, pending, busy, error, perform, reload } = plan;
  const [callback, setCallback] = useState('');
  const [welcome, setWelcome] = useState(false);
  const id = account?.id ?? '';

  useEffect(() => {
    if (!pending) setCallback('');
    if (account?.enabled && !localStorage.getItem('mila.chatgpt.welcome')) {
      setWelcome(true);
      localStorage.setItem('mila.chatgpt.welcome', '1');
    }
  }, [account?.enabled, pending]);

  function login(key: string) {
    // Open synchronously in the click handler so popup protection allows it.
    const tab = window.open('about:blank', '_blank');
    if (tab) tab.opener = null;
    void perform(async () => {
      if (!tab) throw new Error('Разрешите всплывающие окна для входа в ChatGPT.');
      try {
        const { url } = await startChatGPTLogin(key);
        tab.location.replace(url);
      } catch (e) {
        tab.close();
        throw e;
      }
    });
  }

  const change = (action: 'logout' | 'resume' | 'select' | 'cancel', key = id) =>
    perform(() => changeChatGPTAccount(action, key));

  return <section className="model-section chatgpt-panel">
    <div className="model-actions">
      <h2>Подписка ChatGPT</h2>
      {account?.connected && <UsageLink />}
    </div>
    {!account?.connected && <p className="model-hint">
      Войдите через OpenAI, чтобы выбирать GPT для каждой роли. Текущие модели останутся прежними до сохранения.
    </p>}
    {!!status?.accounts.length && <label className="model-field">
      <span>Аккаунт для всех ролей ChatGPT</span>
      <select value={id} disabled={busy || pending} onChange={event => {
        const key = event.target.value;
        if (status.accounts.find(row => row.id === key)?.connected) void change('select', key);
        else login(key);
      }}>
        {!id && <option value="" disabled>Выберите аккаунт</option>}
        {status.accounts.map((row, i) => <option key={row.id} value={row.id}>
          {i + 1} · {row.email || 'Регистрация'}{!row.connected ? ' · нужен вход' : ''}
        </option>)}
      </select>
    </label>}
    {account?.connected && <p className="model-hint">{account.enabled
      ? 'Подписка подключена. Запросы расходуют общий лимит с Codex и ChatGPT Work.'
      : 'Аккаунт подключён. Чтобы выбирать GPT, разрешите использование подписки.'}</p>}
    {account?.reason && <div role="status" className="model-result">
      {account.reason === 'limit' ? 'Достигнут лимит ChatGPT.' : 'OpenAI временно недоступен.'}
      {' '}Работают настроенные резервные модели. Остальные роли ChatGPT приостановлены.
      {' '}Следующая попытка при запросе после {new Date(account.retry_at * 1000).toLocaleString('ru-RU')}.
    </div>}
    {pending ? <>
      <p role="status">Завершите вход во вкладке OpenAI. Подтверждение действует 10 минут.</p>
      <details>
        <summary>Вход с другого устройства или страница не открылась</summary>
        <form className="model-form" onSubmit={event => {
          event.preventDefault();
          void perform(() => completeChatGPTLogin(callback));
          setCallback('');
        }}>
          <p className="model-hint">Если после входа адрес 127.0.0.1 не открылся, скопируйте его целиком из адресной строки и вставьте сюда. В нём одноразовый код. Никому его не отправляйте.</p>
          <label className="model-field">
            <span>Адрес возврата OpenAI</span>
            <input type="password" autoComplete="off" value={callback} onChange={e => setCallback(e.target.value)} />
          </label>
          <button type="submit" className="model-primary" disabled={busy || !callback.trim()}>Завершить вход</button>
        </form>
      </details>
      <button className="btn-subtle" disabled={busy} onClick={() => void change('cancel')}>Отменить вход</button>
    </> : <div className="model-actions">
      {!account?.enabled && <button className="chatgpt-login" disabled={busy} onClick={() => login(id)}>
        {account?.connected ? 'Разрешить использование подписки' : 'Войти через ChatGPT'}
      </button>}
      {account?.reason && <button className="model-primary" disabled={busy} onClick={() => void change('resume')}>Вернуть GPT сейчас</button>}
      {account?.enabled && <>
        <button className="btn-subtle" disabled={busy} onClick={reload}>Обновить модели</button>
        <button className="btn-subtle" disabled={busy} onClick={() => login(id)}>Войти повторно</button>
      </>}
      {!!status?.accounts.length && <button className="btn-subtle" disabled={busy} onClick={() => login('')}>Добавить аккаунт</button>}
      {account?.connected && <button className="btn-subtle" disabled={busy} onClick={() => void change('logout')}>Выйти</button>}
    </div>}
    {(error || status?.error) && <p role="alert" className="model-error">{error || status?.error}</p>}
    {welcome && <Modal title="Подписка ChatGPT подключена" onClose={() => setWelcome(false)}>
      <p>Выберите ChatGPT в настройках нужной роли. Её запросы и контекст будут отправляться в OpenAI и расходовать лимит подписки или разрешённые вами кредиты.</p>
      <UsageLink />
    </Modal>}
  </section>;
}
