import { ReactNode, useEffect, useRef } from 'react';

/** A native dialog keeps keyboard focus inside and restores it when dismissed. */
export default function Modal({ title, onClose, children }: {
  title: string; onClose: () => void; children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  return (
    <dialog ref={ref} className="dialog" aria-labelledby="dialog-title"
      onCancel={event => { event.preventDefault(); onClose(); }}
      onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="dialog-surface">
        <header className="dialog-header">
          <h2 id="dialog-title">{title}</h2>
          <button type="button" className="btn-subtle" onClick={onClose}>Закрыть</button>
        </header>
        <div className="dialog-body">{children}</div>
      </div>
    </dialog>
  );
}
