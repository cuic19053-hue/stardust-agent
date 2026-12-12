import type { ButtonHTMLAttributes, ReactNode } from 'react';

export function Button({ children, variant = 'secondary', className = '', ...props }: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: 'primary' | 'secondary' | 'quiet' | 'light'; className?: string }) {
  return <button type="button" className={`button button-${variant} ${className}`} {...props}>{children}</button>;
}

export function Tag({ children, tone = 'neutral', className = '' }: { children: ReactNode; tone?: 'neutral' | 'warning' | 'blue' | 'outline'; className?: string }) {
  return <span className={`tag tag-${tone} ${className}`}>{children}</span>;
}

export function Logo({ compact = false }: { compact?: boolean }) {
  return <div className={`brand ${compact ? 'brand-compact' : ''}`}>
    <img className="brand-symbol brand-logo" src="/logo.png" width="36" height="36" alt="星尘 Stardust" />
    {!compact && <div className="brand-copy"><strong>Stardust Agent</strong><small>把材料，写成有依据的文稿</small></div>}
  </div>;
}

export function Modal({ title, children, onClose, wide = false }: { title: string; children: ReactNode; onClose: () => void; wide?: boolean }) {
  return <div className="modal-backdrop" onClick={onClose}>
    <section className={`modal ${wide ? 'modal-wide' : ''}`} role="dialog" aria-modal="true" aria-label={title} onClick={(event) => event.stopPropagation()}>
      <header className="modal-heading"><h2>{title}</h2><Button variant="quiet" onClick={onClose} aria-label="关闭弹窗" autoFocus>关闭</Button></header>
      {children}
    </section>
  </div>;
}

export function EmptyState({ icon, title, description, children }: { icon: ReactNode; title: string; description: string; children?: ReactNode }) {
  return <div className="empty-state"><div className="empty-icon">{icon}</div><h3>{title}</h3><p>{description}</p>{children}</div>;
}
