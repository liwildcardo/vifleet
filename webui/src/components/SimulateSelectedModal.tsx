/**
 * "Simulate selected clients" dialog shared by the Wireless and Wired pages.
 *
 * The fleet simulation page always targets `indices: 'all'`, but the legacy
 * single-device SimPanel also offered 开始所选. This small dialog restores that
 * capability: the selected client indices (grouped per device by
 * `useScopedStatus`) are started with one per-device `apiStartSimulation` call
 * through `runAcross`, so only the selected clients download. Every start uses
 * the complete verified preset pool continuously; only the rate is configurable.
 */

import { useEffect, useState } from 'react';
import { App as AntdApp, InputNumber, Modal, Typography } from 'antd';
import { downloadPresets } from '../data/downloadPresets';
import { useI18n } from '../i18n';
import type { SimClientType } from '../fleet-api';
import { presetDownloadUrls } from '../simulation-config';

const { Text } = Typography;

export interface SimulateSelectedModalProps {
  open: boolean;
  clientType: SimClientType;
  /** Selected client indices grouped per device (selection snapshot). */
  groups: Map<string, number[]>;
  defaultRate: number;
  onCancel: () => void;
  /** Parent closes the modal and runs the per-device fan-out. */
  onStart: (urls: string[], rateLimitMbps: number) => void;
}

export default function SimulateSelectedModal({
  open,
  clientType,
  groups,
  defaultRate,
  onCancel,
  onStart,
}: SimulateSelectedModalProps): JSX.Element {
  const { t } = useI18n();
  const { message } = AntdApp.useApp();
  const [rate, setRate] = useState(defaultRate);

  // Opening the dialog always starts from the current rate default.
  useEffect(() => {
    if (!open) return;
    setRate(defaultRate);
  }, [open, defaultRate]);

  const clients = [...groups.values()].reduce((sum, indices) => sum + indices.length, 0);
  const devices = groups.size;
  const typeLabel =
    clientType === 'wired' ? t('sim_client_type_wired') : t('sim_client_type_wireless');

  const submit = () => {
    if (downloadPresets.length === 0) {
      message.warning(t('sim_url_required'));
      return;
    }
    if (!Number.isFinite(rate) || rate < 0.1) {
      message.warning(t('sim_rate_invalid'));
      return;
    }
    onStart(presetDownloadUrls(), rate);
  };

  return (
    <Modal
      open={open}
      title={t('sim_selected_title')}
      onCancel={onCancel}
      onOk={submit}
      okText={t('sim_selected_action')}
      cancelText={t('cancel')}
      width={620}
      centered
      destroyOnClose
    >
      <div data-sim-selected-modal={clientType}>
        <p className="sim__hint" data-sim-selected-hint="1">
          {t('sim_selected_hint', { type: typeLabel, clients, devices })}
        </p>

        <div className="sim__form">
          <Text type="secondary">{t('sim_preset')}</Text>
          <Text className="sim__hint" data-sim-selected-pool={downloadPresets.length}>
            {t('sim_random_pool_hint', { count: downloadPresets.length })}
          </Text>
        </div>
        <div className="sim__form">
          <Text type="secondary">{t('sim_rate_limit')}</Text>
          <InputNumber
            min={0.1}
            step={0.5}
            value={rate}
            onChange={(value) =>
              setRate(typeof value === 'number' && Number.isFinite(value) ? value : 1)
            }
            suffix="Mbps"
            aria-label={t('sim_rate_limit')}
            data-sim-selected-rate="1"
          />
        </div>
      </div>
    </Modal>
  );
}
