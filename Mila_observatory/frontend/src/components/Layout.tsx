import React, { useEffect, useRef, useState } from 'react';
import { Link, NavLink, useLocation } from 'react-router-dom';

const groups = [
  { title: 'Наблюдение', items: [
    { path: '/', label: 'Обзор', icon: '◉' },
    { path: '/pipeline', label: 'Журнал ходов', icon: '≋' },
    { path: '/sleep', label: 'Сон', icon: '☾' },
    { path: '/state-agent', label: 'Потребности', icon: '◔' },
  ] },
  { title: 'Общение', items: [
    { path: '/users', label: 'Собеседники', icon: '◎' },
    { path: '/groups', label: 'Группы', icon: '◫' },
    { path: '/memory', label: 'Память', icon: '▤' },
    { path: '/test-chat', label: 'Тестовый чат', icon: '✎' },
  ] },
  { title: 'Настройки', items: [
    { path: '/model', label: 'Модели', icon: '⬡' },
    { path: '/personality', label: 'Персона', icon: '◇' },
    { path: '/tools', label: 'Инструменты', icon: '⊞' },
    { path: '/config', label: 'Конфигурация', icon: '☷' },
  ] },
];

export default function Layout({ children }: { children: React.ReactNode }) {
  const { pathname } = useLocation();
  const [menuOpen, setMenuOpen] = useState(false);
  const menuButton = useRef<HTMLButtonElement>(null);
  const main = useRef<HTMLElement>(null);
  const lastPath = useRef(pathname);

  useEffect(() => {
    const current = groups.flatMap(group => group.items).find(item =>
      pathname === item.path || (item.path === '/users' && pathname.startsWith('/users/')));
    document.title = current ? `${current.label} · Mila Observatory` : 'Mila Observatory';
    setMenuOpen(false);
    if (lastPath.current !== pathname) {
      main.current?.focus({ preventScroll: true });
      window.scrollTo(0, 0);
      lastPath.current = pathname;
    }
  }, [pathname]);

  return (
    <div className="shell">
      <a className="skip-link" href="#content">К содержимому</a>
      <aside className="sidebar" onKeyDown={event => {
        if (menuOpen && event.key === 'Escape') {
          setMenuOpen(false);
          menuButton.current?.focus();
        }
      }}>
        <div className="brand-row">
          <Link className="brand" to="/" aria-label="Mila Observatory — обзор" onClick={() => setMenuOpen(false)}>
            <img src="/icons/observatory-logo.png" alt="" width="44" height="44" />
            <span>Mila<small>Observatory</small></span>
          </Link>
          <button className="menu-toggle" ref={menuButton} aria-controls="sections"
            aria-expanded={menuOpen} onClick={() => setMenuOpen(open => !open)}>
            <span aria-hidden="true">{menuOpen ? '×' : '☰'}</span> Меню
          </button>
        </div>
        <nav id="sections" className={menuOpen ? 'navigation is-open' : 'navigation'} aria-label="Разделы Observatory">
          {groups.map(group => (
            <div className="nav-group" key={group.title}>
              <h2>{group.title}</h2>
              {group.items.map(item => (
                <NavLink key={item.path} to={item.path} end={item.path === '/'}
                  onClick={() => setMenuOpen(false)}>
                  <span className="nav-icon" aria-hidden="true">{item.icon}</span>
                  {item.label}
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
      </aside>
      <main id="content" className="workspace" ref={main} tabIndex={-1}>{children}</main>
    </div>
  );
}
