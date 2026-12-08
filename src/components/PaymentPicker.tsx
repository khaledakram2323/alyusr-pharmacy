import { Banknote, Check, Copy, CreditCard, Landmark, Smartphone, type LucideIcon } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useLang } from '../context/LanguageContext';
import { SITE } from '../data/site';
import type { PaymentMethod } from '../types';

interface Option {
  id: PaymentMethod;
  icon: LucideIcon;
  /** Number the customer transfers to (InstaPay / Vodafone Cash). */
  number?: string;
  soon?: boolean;
}

/** Payment methods in display order. A transfer method with no number configured in SITE.payments is hidden. */
export function paymentOptions(): Option[] {
  const options: Option[] = [
    { id: 'cod', icon: Banknote },
    { id: 'instapay', icon: Landmark, number: SITE.payments.instapay.trim() },
    { id: 'vodafone', icon: Smartphone, number: SITE.payments.vodafoneCash.trim() },
    { id: 'card', icon: CreditCard, soon: true },
  ];
  return options.filter((option) => option.number === undefined || option.number !== '');
}

/** The number to transfer to for a payment method, or null for cash / card. */
export function transferNumber(method: PaymentMethod): string | null {
  return paymentOptions().find((option) => option.id === method)?.number ?? null;
}

/** "Transfer to 010 70 33 4000 [copy]" box with the instructions for InstaPay / Vodafone Cash. */
export function TransferBox({ method, compact = false }: { method: PaymentMethod; compact?: boolean }) {
  const { t } = useLang();
  const [copied, setCopied] = useState(false);
  const number = transferNumber(method);

  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 1800);
    return () => window.clearTimeout(timer);
  }, [copied]);

  if (!number) return null;

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(number.replace(/\s/g, ''));
      setCopied(true);
    } catch {
      /* clipboard blocked — the number is still on screen */
    }
  };

  return (
    <div className={`rounded-xl border border-dashed border-brand-300 bg-brand-50 p-3 text-start ${compact ? '' : 'mt-2.5'}`}>
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="text-[11px] font-semibold text-muted">
            {t.cart.transferTo} · {t.cart.payment[method]}
          </p>
          <p dir="ltr" className="num text-lg font-bold tracking-wide text-brand-800 rtl:text-end">
            {number}
          </p>
        </div>
        <button
          type="button"
          onClick={copy}
          aria-label={t.cart.copy}
          className="flex h-9 shrink-0 items-center gap-1.5 rounded-lg border border-brand-200 px-3 text-xs font-semibold text-brand-800 transition hover:bg-tint"
        >
          {copied ? <Check className="size-4" aria-hidden="true" /> : <Copy className="size-4" aria-hidden="true" />}
          {copied ? t.cart.copied : t.cart.copy}
        </button>
      </div>
      <p className="mt-2 text-xs leading-relaxed text-ink/80">{t.cart.transferNote}</p>
    </div>
  );
}

/** Radio list of payment methods for the checkout form. Visa / Mastercard is shown disabled with a "Soon" badge. */
export function PaymentPicker({ value, onChange }: { value: PaymentMethod; onChange: (method: PaymentMethod) => void }) {
  const { t } = useLang();
  return (
    <fieldset>
      <legend className="text-xs font-semibold text-muted">{t.cart.paymentLabel}</legend>
      <div className="mt-1.5 grid grid-cols-2 gap-2">
        {paymentOptions().map(({ id, icon: Icon, soon }) => {
          const selected = value === id;
          return (
            <label
              key={id}
              className={`relative flex min-h-16 items-start gap-2.5 rounded-xl border p-2.5 transition ${
                soon
                  ? 'cursor-not-allowed border-line opacity-55'
                  : selected
                    ? 'cursor-pointer border-brand-500 bg-surface ring-1 ring-brand-500'
                    : 'cursor-pointer border-line bg-mist hover:border-brand-300'
              }`}
            >
              <input
                type="radio"
                name="payment"
                value={id}
                checked={selected}
                disabled={soon}
                onChange={() => onChange(id)}
                className="sr-only"
              />
              <Icon className={`mt-0.5 size-4.5 shrink-0 ${selected ? 'text-brand-600' : 'text-muted'}`} aria-hidden="true" />
              <span className="min-w-0">
                <span className="block text-[13px] font-bold leading-tight text-ink">{t.cart.payment[id]}</span>
                <span className="mt-0.5 block text-[11px] leading-snug text-muted">{t.cart.paymentSub[id]}</span>
              </span>
              {soon && (
                <span className="absolute -top-2 end-2 rounded-full bg-coral-50 px-2 py-0.5 text-[10px] font-bold text-coral-700">
                  {t.cart.soon}
                </span>
              )}
            </label>
          );
        })}
      </div>
      <TransferBox method={value} />
    </fieldset>
  );
}
