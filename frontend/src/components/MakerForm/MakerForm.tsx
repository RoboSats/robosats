import React, { useContext, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ButtonGroup,
  Slider,
  Switch,
  Tooltip,
  Button,
  Checkbox,
  Grid,
  Typography,
  TextField,
  Select,
  FormHelperText,
  MenuItem,
  FormControl,
  FormControlLabel,
  Box,
  useTheme,
  Collapse,
  IconButton,
  Skeleton,
  CircularProgress,
} from '@mui/material';

import { type LimitList, defaultMaker, type Order } from '../../models';

import { LocalizationProvider, MobileTimePicker } from '@mui/x-date-pickers';
import { AdapterDateFns } from '@mui/x-date-pickers/AdapterDateFns';
import { StoreTokenDialog, NoRobotDialog, F2fMapDialog, UsedRobotDialog } from '../Dialogs';

import { FlagWithProps } from '../Icons';
import AutocompletePayments from './AutocompletePayments';
import AmountRange from './AmountRange';
import currencyDict from '../../utils/currencies';
import { amountToString, computeSats, pn } from '../../utils';
import { useBondEstimate } from '../../hooks/useBondEstimate';
import useLegacyMode from '../../hooks/useLegacyMode';

import { SelfImprovement, Lock, DeleteSweep, Edit, Map } from '@mui/icons-material';
import DashboardCustomizeIcon from '@mui/icons-material/DashboardCustomize';
import { LoadingButton } from '@mui/lab';
import { fiatMethods } from '../PaymentMethods';
import { AppContext, type UseAppStoreType } from '../../contexts/AppContext';
import SelectCoordinator from './SelectCoordinator';
import { FederationContext, type UseFederationStoreType } from '../../contexts/FederationContext';
import { GarageContext, type UseGarageStoreType } from '../../contexts/GarageContext';
import { useNavigate } from 'react-router-dom';
import { sha256 } from 'js-sha256';
import AddNewPaymentMethodDialog from '../Dialogs/AddNewPaymentMethodDialog';

interface MakerFormProps {
  amountRangeState?: [boolean, (enabled: boolean) => void];
  disableRequest?: boolean;
  collapseAll?: boolean;
  onSubmit?: () => void;
  onReset?: () => void;
  submitButtonLabel?: string;
}

const MakerForm = ({
  amountRangeState,
  disableRequest = false,
  collapseAll = false,
  onSubmit = () => {},
  onReset = () => {},
  submitButtonLabel = 'Create Order',
}: MakerFormProps): React.JSX.Element => {
  const { fav, setFav, settings, navigateToPage } = useContext<UseAppStoreType>(AppContext);
  const { federation } = useContext<UseFederationStoreType>(FederationContext);
  const { federationUpdatedAt } = useContext<UseAppStoreType>(AppContext);
  const { maker, setMaker, garage } = useContext<UseGarageStoreType>(GarageContext);

  const { t } = useTranslation();
  const theme = useTheme();
  const navigate = useNavigate();

  const [badRequest, setBadRequest] = useState<string | null>(null);
  const [amountLimits, setAmountLimits] = useState<number[]>([1, 1000]);
  const [currentPrice, setCurrentPrice] = useState<number>();
  const [currencyCode, setCurrencyCode] = useState<string>('USD');

  const [addNewPaymentMethodOpen, setAddNewPaymentMethodOpen] = useState<boolean>(false);
  const [hasCustomPaymentMethod, setHasCustomPaymentMethod] = useState<boolean>(false);
  const [openNoRobot, setOpenNoRobot] = useState<boolean>(false);
  const [openStoreToken, setOpenStoreToken] = useState<boolean>(false);
  const [openUsedRobotDialog, setOpenUsedRobotDialog] = useState<boolean>(false);
  const [usedRobotHasActiveOrder, setUsedRobotHasActiveOrder] = useState<boolean>(false);
  const [openWorldmap, setOpenWorldmap] = useState<boolean>(false);
  const [submittingRequest, setSubmittingRequest] = useState<boolean>(false);
  const [changingRobot, setChangingRobot] = useState<boolean>(false);
  const localAmountRangeState = useState(true);
  const [amountRangeEnabled, setAmountRangeEnabled] = amountRangeState ?? localAmountRangeState;
  const [hasRangeError, setHasRangeError] = useState<boolean>(false);
  const [openPublicDuration, setOpenPublicDuration] = useState<boolean>(false);
  const [openEscrowTimer, setOpenEscrowTimer] = useState<boolean>(false);
  const [limits, setLimits] = useState<LimitList>({});

  const amountSafeThresholds = [1.03, 0.98];

  useEffect(() => {
    setCurrencyCode(currencyDict[String(fav.currency === 0 ? 1 : fav.currency)]);
  }, [federationUpdatedAt]);

  useEffect(() => {
    updateCoordinatorInfo();
  }, [maker.coordinator]);

  const updateCoordinatorInfo = (): void => {
    if (maker.coordinator != null) {
      const slot = garage.getSlot();
      slot?.fetchActiveOrder(federation);

      const coordinator = federation.getCoordinator(maker.coordinator);
      if (!coordinator) return;
      const existingLimits = coordinator.limits;
      if (existingLimits && Object.keys(existingLimits).length > 0) {
        // Limits already loaded by loadCoordinatorData() — update local state directly.
        updateAmountLimits(existingLimits, fav.currency, maker.premium ?? 0);
        updateCurrentPrice(existingLimits, fav.currency, maker.premium ?? 0);
        setLimits(existingLimits);
      } else {
        // Fallback: coordinator was unreachable at startup — try again now.
        coordinator.loadLimits(() => {
          const newLimits = coordinator.limits;
          if (newLimits && Object.keys(newLimits).length !== 0) {
            updateAmountLimits(newLimits, fav.currency, maker.premium ?? 0);
            updateCurrentPrice(newLimits, fav.currency, maker.premium ?? 0);
            setLimits(newLimits);
          }
        });
      }
    }
  };
  useEffect(() => {
    // Set the default coordinator only once discovery has settled: at that
    // point the lottery order is final and removed coordinators are gone.
    if (federation.federationListLoaded) {
      setMaker((maker) => ({ ...maker, coordinator: federation.getCoordinatorsAlias()[0] }));
    }
  }, [federation.federationListLoaded]);

  const updateAmountLimits = function (
    limitList: LimitList,
    currency: number,
    premium: number,
  ): void {
    const index = currency === 0 ? 1 : currency;
    let minAmountLimit: number = limitList[index].min_amount * (1 + premium / 100);
    let maxAmountLimit: number = limitList[index].max_amount * (1 + premium / 100);

    const coordinatorSizeLimit =
      ((federation.getCoordinator(maker.coordinator)?.size_limit ?? 0) / 100000000) *
      limitList[index].price;
    maxAmountLimit = Math.min(coordinatorSizeLimit, maxAmountLimit);

    // apply thresholds to ensure good request
    minAmountLimit = minAmountLimit * amountSafeThresholds[0];
    maxAmountLimit = maxAmountLimit * amountSafeThresholds[1];
    setAmountLimits([minAmountLimit, maxAmountLimit]);
  };

  const updateCurrentPrice = function (
    limitsList: LimitList,
    currency: number,
    premium: number,
  ): void {
    const index = currency === 0 ? 1 : currency;
    const price = limitsList[index].price * (1 + premium / 100);

    setCurrentPrice(parseFloat(Number(price).toPrecision(5)));
  };

  const handleCurrencyChange = function (newCurrency: number): void {
    const currencyCode: string = currencyDict[String(newCurrency)];
    setCurrencyCode(currencyCode);
    setFav((prev) => {
      return {
        ...prev,
        currency: newCurrency,
        mode: newCurrency === 1000 ? 'swap' : 'fiat',
      };
    });
    updateAmountLimits(limits, newCurrency, maker.premium ?? 0);
    updateCurrentPrice(limits, newCurrency, maker.premium ?? 0);

    if (makerHasAmountRange) {
      const minAmount = parseFloat(Number(limits[newCurrency].min_amount).toPrecision(2));
      const maxAmount = parseFloat(Number(limits[newCurrency].max_amount).toPrecision(2));
      if (
        parseFloat(String(maker.minAmount ?? 0)) < minAmount ||
        parseFloat(String(maker.minAmount ?? 0)) > maxAmount ||
        parseFloat(String(maker.maxAmount ?? 0)) > maxAmount ||
        parseFloat(String(maker.maxAmount ?? 0)) < minAmount
      ) {
        setMaker({
          ...maker,
          minAmount: parseFloat((maxAmount * 0.25).toPrecision(2)),
          maxAmount: parseFloat((maxAmount * 0.75).toPrecision(2)),
        });
      }
    }
  };

  const makerHasAmountRange = useMemo(() => {
    return maker.advancedOptions && amountRangeEnabled;
  }, [maker.advancedOptions, amountRangeEnabled]);

  const handlePaymentMethodChange = function (paymentArray: string[]): void {
    let str = '';
    const arrayLength = paymentArray.length;
    let includesCash = false;

    for (let i = 0; i < arrayLength; i++) {
      str += paymentArray[i] + ' ';
      if (paymentArray[i].includes('F2F')) {
        includesCash = true;
        if (i === arrayLength - 1) {
          setOpenWorldmap(true);
        }
      }
    }
    const paymentMethodText = str.slice(0, -1);

    setMaker((maker) => {
      return {
        ...maker,
        paymentMethods: paymentArray,
        paymentMethodsText: paymentMethodText,
        badPaymentMethod: paymentMethodText.length > 50,
        latitude: includesCash ? maker.latitude : null,
        longitude: includesCash ? maker.longitude : null,
      };
    });
  };

  const handlePremiumChange: React.ChangeEventHandler<HTMLInputElement | HTMLTextAreaElement> =
    function ({ target: { value } }): void {
      const max = fav.mode === 'fiat' ? 999 : 99;
      const min = -100;
      const newPremium = Math.floor(Number(value) * Math.pow(10, 2)) / Math.pow(10, 2);
      let premium: number = isNaN(newPremium) ? 0 : newPremium;
      let badPremiumText: string = '';
      if (newPremium > 999) {
        badPremiumText = t('Must be less than {{max}}%', { max });
        premium = 999;
      } else if (newPremium <= -100) {
        badPremiumText = t('Must be more than {{min}}%', { min });
        premium = -99.99;
      }
      updateCurrentPrice(limits, fav.currency, premium);
      updateAmountLimits(limits, fav.currency, premium);
      setMaker({
        ...maker,
        premium: isNaN(newPremium) || value === '' ? null : premium,
        badPremiumText,
      });
    };

  const buildOrderAttributes = (): object => ({
    type: fav.type === 0 ? 1 : 0,
    currency: fav.currency === 0 ? 1 : fav.currency,
    amount: makerHasAmountRange ? null : maker.amount,
    has_range: makerHasAmountRange,
    min_amount: makerHasAmountRange ? maker.minAmount : null,
    max_amount: makerHasAmountRange ? maker.maxAmount : null,
    payment_method: maker.paymentMethodsText === '' ? 'not specified' : maker.paymentMethodsText,
    premium: !maker.premium ? 0 : maker.premium,
    satoshis: null,
    public_duration: maker.publicDuration,
    escrow_duration: maker.escrowDuration,
    bond_size: maker.bondSize,
    latitude: maker.latitude,
    longitude: maker.longitude,
    shortAlias: maker.coordinator,
    password: maker.password ? sha256(maker.password) : null,
    description: maker.description ? maker.description : null,
  });

  const submitOrder = (): void => {
    void garage
      .makeOrderWithRecovery(federation, buildOrderAttributes())
      .then((order: Order) => {
        if (order.id) {
          navigateToPage(`order/${order.shortAlias}/${order.id}`, navigate);
          clearMaker();
        } else if (order?.bad_request) {
          setBadRequest(order?.bad_request);
        }
        setSubmittingRequest(false);
      })
      .catch(() => {
        setBadRequest('Request error');
        setSubmittingRequest(false);
      });
  };

  const handleCreateOrder = function (): void {
    const slot = garage.getSlot();

    if (!disableRequest && maker.coordinator && slot) {
      setSubmittingRequest(true);

      const slotHasBeenUsed = Boolean(slot.activeOrder ?? slot.lastOrder);
      if (garage.garageKey && slotHasBeenUsed && !slot.isReusable()) {
        setSubmittingRequest(false);
        setOpenStoreToken(false);
        setUsedRobotHasActiveOrder(Boolean(slot.activeOrder));
        setOpenUsedRobotDialog(true);
        return;
      }

      submitOrder();
    }
    setOpenStoreToken(false);
  };

  const handleChangeRobotAndCreate = (): void => {
    setChangingRobot(true);
    const currentIndex = garage.getCurrentAccountIndex();
    void garage
      .findNextUnusedAccount(federation, currentIndex + 1)
      .then(async (nextIndex) => {
        await garage.setAccountIndex(federation, nextIndex);
        garage.publishAccountRecovery(federation, nextIndex);
      })
      .then(() => {
        setOpenUsedRobotDialog(false);
        setSubmittingRequest(true);
        submitOrder();
      })
      .catch(() => {
        setBadRequest('Could not switch to a new robot. Please try again.');
        setOpenUsedRobotDialog(false);
      })
      .finally(() => {
        setChangingRobot(false);
      });
  };

  const handleChangePublicDuration = function (date: Date): void {
    const d = new Date(date);
    const hours: number = d.getHours();
    const minutes: number = d.getMinutes();

    const totalSecs: number = hours * 60 * 60 + minutes * 60;

    setMaker({
      ...maker,
      publicExpiryTime: date,
      publicDuration: totalSecs,
    });
  };

  const handlePasswordChange = function (event: React.ChangeEvent<HTMLInputElement>): void {
    setMaker({
      ...maker,
      password: event.target.value,
    });
  };

  const handleDescriptionChange = function (event: React.ChangeEvent<HTMLInputElement>): void {
    setMaker({
      ...maker,
      description: event.target.value,
      badDescription: event.target.value.length > 240,
    });
  };

  const handleChangeEscrowDuration = function (date: Date): void {
    const d = new Date(date);
    const hours: number = d.getHours();
    const minutes: number = d.getMinutes();

    const totalSecs: number = hours * 60 * 60 + minutes * 60;

    setMaker({
      ...maker,
      escrowExpiryTime: date,
      escrowDuration: totalSecs,
    });
  };

  const handleClickAdvanced = function (): void {
    if (maker.advancedOptions) {
      setMaker({ ...maker, advancedOptions: false });
    } else {
      resetRange(true);
    }
  };

  const handleAddNewPaymentMethod: (newPaymentMethod: string) => void = (newPaymentMethod) => {
    handlePaymentMethodChange([...maker.paymentMethods, newPaymentMethod]);
    setAddNewPaymentMethodOpen(false);
  };

  const resetRange = function (advancedOptions: boolean): void {
    const index = fav.currency === 0 ? 1 : fav.currency;
    const minAmount =
      maker.amount !== null
        ? parseFloat((maker.amount / 2).toPrecision(2))
        : parseFloat(Number(limits[index].max_amount * 0.25).toPrecision(2));
    const maxAmount =
      maker.amount !== null
        ? maker.amount
        : parseFloat(Number(limits[index].max_amount * 0.75).toPrecision(2));

    setMaker({
      ...maker,
      advancedOptions,
      minAmount,
      maxAmount,
    });
  };

  const handleClickAmountRangeEnabled = function (
    _e: React.ChangeEvent<HTMLInputElement>,
    checked: boolean,
  ): void {
    setAmountRangeEnabled(checked);
  };

  const amountLabel = useMemo(() => {
    if (!(maker.coordinator != null)) return;

    const info = federation.getCoordinator(maker.coordinator)?.info;
    const defaultRoutingBudget = 0.001;
    let label = t('Amount');
    let helper = '';
    let swapSats: string | undefined = '0';
    if (fav.mode === 'swap') {
      if (fav.type === 1) {
        swapSats = computeSats({
          amount: Number(maker.amount),
          premium: Number(maker.premium),
          fee: -(info?.maker_fee ?? 0),
          routingBudget: defaultRoutingBudget,
        });
        label = t('Onchain amount to send (BTC)');
        helper = t('You receive approx {{swapSats}} LN Sats (fees might vary)', {
          swapSats,
        });
      } else if (fav.type === 0) {
        swapSats = computeSats({
          amount: Number(maker.amount),
          premium: Number(maker.premium),
          fee: info?.maker_fee ?? 0,
        });
        label = t('Onchain amount to receive (BTC)');
        helper = t('You send approx {{swapSats}} LN Sats (fees might vary)', {
          swapSats,
        });
      }
    }
    return { label, helper, swapSats };
  }, [fav, maker.amount, maker.premium, federationUpdatedAt]);

  const { isLegacyMode, legacyDisabledTooltip } = useLegacyMode();

  const disableSubmit = useMemo(() => {
    return (
      !federation.federationListLoaded ||
      isLegacyMode ||
      fav.type == null ||
      (!makerHasAmountRange &&
        maker.amount &&
        (maker.amount < amountLimits[0] || maker.amount > amountLimits[1])) ||
      maker.badPaymentMethod ||
      (maker.amount == null && (!makerHasAmountRange || (Object.keys(limits)?.length ?? 0) < 1)) ||
      (makerHasAmountRange && hasRangeError) ||
      (!makerHasAmountRange && maker.amount && maker.amount <= 0) ||
      maker.badPremiumText !== '' ||
      Object.keys(federation.getCoordinator(maker.coordinator)?.limits ?? {}).length === 0 ||
      (maker.premium !== null && typeof maker.premium !== 'number') ||
      maker.paymentMethods.length === 0 ||
      maker.badDescription
    );
  }, [
    maker,
    maker.premium,
    amountLimits,
    federationUpdatedAt,
    fav.type,
    makerHasAmountRange,
    isLegacyMode,
  ]);

  const clearMaker = function (): void {
    setFav((prev) => {
      return { ...prev, type: null, currency: 0, mode: 'fiat' };
    });
    setMaker(defaultMaker);
    handleCurrencyChange(0);
    handlePaymentMethodChange([]);
  };

  const handleAddLocation = (pos: [number, number]): void => {
    if (pos?.length === 2) {
      setMaker((maker) => {
        return {
          ...maker,
          latitude: parseFloat(pos[0].toPrecision(6)),
          longitude: parseFloat(pos[1].toPrecision(6)),
        };
      });
      const cashMethod = maker.paymentMethods.find((method) => method === 'cash');
      if (cashMethod !== null) {
        const newMethods = maker.paymentMethods;
        const cash = fiatMethods.find((method) => method.icon === 'cash');
        if (cash) {
          newMethods.unshift(cash.name);
          handlePaymentMethodChange(newMethods);
        }
      }
    }
  };

  const currencyFormatter = new Intl.NumberFormat(settings.language);

  const getDisabledMessage = () => {
    if (!federation.federationListLoaded) {
      return t('Loading coordinator list...');
    }
    if (isLegacyMode) {
      return legacyDisabledTooltip;
    }
    if (currentPrice === undefined) {
      return t('The Bitcoin price is not synchronized.');
    }
    if (fav.type == null) {
      return t('Please select if you want to buy or sell.');
    }
    if (
      !makerHasAmountRange &&
      maker.amount &&
      (maker.amount < amountLimits[0] || maker.amount > amountLimits[1])
    ) {
      return t('The amount is outside the allowed limits.');
    }
    if (maker.badPaymentMethod) {
      return t('The payment method is not valid.');
    }
    if (maker.amount == null && (!makerHasAmountRange || (Object.keys(limits)?.length ?? 0) < 1)) {
      return t('Please enter an amount.');
    }
    if (makerHasAmountRange && hasRangeError) {
      return t('The amount range is not valid.');
    }
    if (!makerHasAmountRange && maker.amount && maker.amount <= 0) {
      return t('The amount must be greater than 0.');
    }
    if (maker.badPremiumText !== '') {
      return t('The premium is not valid.');
    }
    if (Object.keys(federation.getCoordinator(maker.coordinator)?.limits ?? {}).length === 0) {
      return t('The coordinator limits are not available.');
    }
    if (typeof maker.premium !== 'number') {
      return t('The premium must be a number.');
    }
    if (maker.paymentMethods.length === 0) {
      return t('Please select a payment method.');
    }
    if (maker.badDescription) {
      return t('The description is not valid.');
    }
    return t('You must fill the form correctly');
  };

  const bondAmount = useBondEstimate({
    maker,
    fav,
    federation,
    currentPrice,
    federationUpdatedAt: federationUpdatedAt ? Date.parse(federationUpdatedAt) : 0,
    amountRangeEnabled,
  });

  const SummaryText = (): React.JSX.Element => {
    return (
      <Box sx={{ display: 'flex', flexDirection: 'column', alignItems: 'center' }}>
        <Typography
          component='h2'
          variant='subtitle2'
          align='center'
          color={disableSubmit ? 'text.secondary' : 'text.primary'}
        >
          {fav.type == null
            ? fav.mode === 'fiat'
              ? t('Order for ')
              : t('Swap of ')
            : fav.type === 1
              ? fav.mode === 'fiat'
                ? t('Buy BTC for ')
                : t('Swap into LN ')
              : fav.mode === 'fiat'
                ? t('Sell BTC for ')
                : t('Swap out of LN ')}
          {fav.mode === 'fiat'
            ? amountToString(
                String(maker.amount ?? 0),
                makerHasAmountRange,
                maker.minAmount ?? 0,
                maker.maxAmount ?? 0,
              )
            : amountToString(
                String((maker.amount ?? 0) * 100000000),
                makerHasAmountRange,
                (maker.minAmount ?? 0) * 100000000,
                (maker.maxAmount ?? 0) * 100000000,
              )}
          {' ' + (fav.mode === 'fiat' ? currencyCode : 'Sats')}
          {(maker.premium ?? 0) === 0
            ? fav.mode === 'fiat'
              ? t(' at market price')
              : ''
            : (maker.premium ?? 0) > 0
              ? t(' at a {{premium}}% premium', { premium: maker.premium })
              : t(' at a {{discount}}% discount', { discount: -(maker.premium ?? 0) })}
        </Typography>
        {bondAmount !== null && (
          <Typography variant='caption' color='text.secondary' sx={{ mt: 0.5 }}>
            {t('Estimated Bond')}: {pn(Number(bondAmount))} Sats
          </Typography>
        )}
      </Box>
    );
  };

  return (
    <Box>
      <NoRobotDialog
        open={openNoRobot}
        onClose={() => {
          setOpenNoRobot(false);
        }}
        onClickGenerateRobot={() =>
          garage.generateRobot(federation).then(() => {
            setOpenNoRobot(false);
            setOpenStoreToken(true);
          })
        }
      />
      <StoreTokenDialog
        open={openStoreToken}
        onClose={() => {
          setOpenStoreToken(false);
        }}
        onClickBack={() => {
          setOpenStoreToken(false);
        }}
        onClickDone={handleCreateOrder}
      />
      <F2fMapDialog
        interactive
        latitude={maker.latitude}
        longitude={maker.longitude}
        open={openWorldmap}
        message={t(
          'To protect your privacy, the exact location you pin will be slightly randomized.',
        )}
        orderType={fav?.type ?? 0}
        onClose={(pos?: [number, number]) => {
          if (pos != null) handleAddLocation(pos);
          setOpenWorldmap(false);
        }}
        zoom={maker.latitude === 0 && maker.longitude === 0 ? 2 : 6}
      />
      <UsedRobotDialog
        open={openUsedRobotDialog}
        action='make'
        hasActiveOrder={usedRobotHasActiveOrder}
        onClose={() => setOpenUsedRobotDialog(false)}
        onChangeRobot={handleChangeRobotAndCreate}
        loading={changingRobot}
      />
      <Collapse in={!collapseAll}>
        <Grid container spacing={0} sx={{ maxHeight: '1em', justifyContent: 'space-between' }}>
          <Grid>
            <IconButton
              sx={{
                width: '1.3em',
                height: '1.3em',
                position: 'relative',
                bottom: '0.2em',
                right: '0.2em',
                color: 'text.secondary',
              }}
              onClick={clearMaker}
            >
              <Tooltip
                placement='top'
                enterTouchDelay={500}
                enterDelay={700}
                enterNextDelay={2000}
                title={t('Clear form')}
              >
                <DeleteSweep sx={{ width: '1em', height: '1em' }} />
              </Tooltip>
            </IconButton>
          </Grid>
          <Grid>
            <Tooltip enterTouchDelay={0} placement='top' title={t('Enable advanced options')}>
              <div
                style={{
                  display: 'flex',
                  width: '4em',
                  height: '1.1em',
                }}
              >
                <Switch
                  size='small'
                  disabled={!federation.federationListLoaded || Object.keys(limits).length === 0}
                  checked={maker.advancedOptions}
                  onChange={handleClickAdvanced}
                />
                {!federation.federationListLoaded || Object.keys(limits).length === 0 ? (
                  <CircularProgress size={15} style={{ marginLeft: 7 }} />
                ) : (
                  <SelfImprovement sx={{ color: 'text.secondary' }} />
                )}
              </div>
            </Tooltip>
          </Grid>
        </Grid>
      </Collapse>

      <Collapse in={!collapseAll}>
        <Grid container spacing={1} sx={{ alignItems: 'center', justifyContent: 'center' }}>
          <Grid>
            <Grid
              container
              direction='row'
              sx={{ alignItems: 'stretch', justifyContent: 'center' }}
            >
              <Collapse in={maker.advancedOptions} orientation='horizontal'>
                <Grid>
                  <FormControl>
                    <FormHelperText sx={{ textAlign: 'center' }}>{t('Swap?')}</FormHelperText>
                    <Checkbox
                      sx={{ position: 'relative', bottom: '0.3em' }}
                      checked={fav.mode === 'swap'}
                      onClick={() => {
                        handleCurrencyChange(fav.mode === 'swap' ? 1 : 1000);
                        handlePaymentMethodChange([]);
                      }}
                    />
                  </FormControl>
                </Grid>
              </Collapse>

              <Grid>
                <FormControl component='fieldset'>
                  <FormHelperText sx={{ textAlign: 'center' }}>
                    {`${fav.mode === 'fiat' ? t('Buy or Sell Bitcoin?') : t('In or Out of Lightning?')} *`}
                  </FormHelperText>
                  <div style={{ textAlign: 'center' }}>
                    <ButtonGroup size='large'>
                      <Box
                        sx={{
                          boxShadow: fav.type === 1 ? 0 : 3,
                          display: 'inline-block',
                          borderBottomLeftRadius: 4,
                          borderTopLeftRadius: 4,
                        }}
                      >
                        <Button
                          size={maker.advancedOptions ? 'small' : 'large'}
                          variant='contained'
                          onClick={() => {
                            setFav((prev) => {
                              return {
                                ...prev,
                                type: 1,
                              };
                            });
                          }}
                          disableElevation={fav.type === 1}
                          sx={{
                            backgroundColor:
                              fav.type === 1 ? 'primary.main' : theme.palette.background.paper,
                            color:
                              fav.type === 1 ? theme.palette.background.paper : 'text.secondary',
                            ':hover': {
                              color: theme.palette.background.paper,
                              backgroundColor: 'primary.main',
                            },
                          }}
                        >
                          {fav.mode === 'fiat' ? t('Buy') : t('Swap In')}
                        </Button>
                      </Box>
                      <Box
                        sx={{
                          boxShadow: fav.type === 0 ? 0 : 3,
                          display: 'inline-block',
                          borderBottomRightRadius: 4,
                          borderTopRightRadius: 4,
                        }}
                      >
                        <Button
                          size={maker.advancedOptions ? 'small' : 'large'}
                          variant='contained'
                          onClick={() => {
                            setFav((prev) => {
                              return {
                                ...prev,
                                type: 0,
                              };
                            });
                          }}
                          color='secondary'
                          sx={{
                            boxShadow: 3,
                            backgroundColor:
                              fav.type === 0 ? 'secondary.main' : theme.palette.background.paper,
                            color: fav.type === 0 ? 'background.secondary' : 'text.secondary',
                            ':hover': {
                              color: theme.palette.background.paper,
                              backgroundColor: 'secondary.main',
                            },
                          }}
                        >
                          {fav.mode === 'fiat' ? t('Sell') : t('Swap Out')}
                        </Button>
                      </Box>
                    </ButtonGroup>
                  </div>
                </FormControl>
              </Grid>
            </Grid>
          </Grid>

          <Grid sx={{ width: '100%' }}>
            <Collapse in={maker.advancedOptions}>
              <FormControlLabel
                control={
                  <Switch
                    size='small'
                    disabled={!maker.advancedOptions}
                    checked={amountRangeEnabled}
                    onChange={handleClickAmountRangeEnabled}
                  />
                }
                sx={{
                  paddingLeft: '1em',
                  color: 'text.secondary',
                  marginTop: '-0.5em',
                  paddingBottom: '0.5em',
                }}
                label={amountRangeEnabled ? t('Amount Range') : t('Exact Amount')}
              />
            </Collapse>
            <Collapse in={makerHasAmountRange}>
              <AmountRange
                currency={fav.currency}
                currencyCode={currencyCode}
                handleCurrencyChange={handleCurrencyChange}
                amountLimits={amountLimits}
                amountSafeThresholds={amountSafeThresholds}
                setHasRangeError={setHasRangeError}
              />
            </Collapse>
            <Collapse in={!makerHasAmountRange}>
              <Grid container>
                <Grid sx={{ width: fav.mode === 'fiat' ? '50%' : '100%' }}>
                  <Tooltip
                    placement='top'
                    enterTouchDelay={500}
                    enterDelay={700}
                    enterNextDelay={2000}
                    title={
                      fav.mode === 'fiat'
                        ? t('Amount of fiat to exchange for bitcoin')
                        : t('Amount of BTC to swap for LN Sats')
                    }
                  >
                    <TextField
                      fullWidth
                      disabled={makerHasAmountRange}
                      variant={makerHasAmountRange ? 'filled' : 'outlined'}
                      error={
                        maker.amount !== null &&
                        (maker.amount < amountLimits[0] || maker.amount > amountLimits[1])
                      }
                      helperText={
                        maker.amount && maker.amount < amountLimits[0]
                          ? t('Must be more than {{minAmount}}', {
                              minAmount: pn(parseFloat(amountLimits[0].toPrecision(2))),
                            })
                          : maker.amount && maker.amount > amountLimits[1]
                            ? t('Must be less than {{maxAmount}}', {
                                maxAmount: pn(parseFloat(amountLimits[1].toPrecision(2))),
                              })
                            : null
                      }
                      label={amountLabel?.label ?? t('Amount')}
                      required={true}
                      value={maker.amount ?? ''}
                      type='number'
                      onChange={(e) => {
                        setMaker({ ...maker, amount: Number(e.target.value) });
                      }}
                    />
                  </Tooltip>
                  {fav.mode === 'swap' && maker.amount ? (
                    <FormHelperText sx={{ textAlign: 'center' }}>
                      {amountLabel?.helper}
                    </FormHelperText>
                  ) : null}
                </Grid>

                {fav.mode === 'fiat' ? (
                  <Grid sx={{ width: '50%' }}>
                    <Select
                      fullWidth
                      sx={{
                        backgroundColor: theme.palette.background.paper,
                        borderRadius: '4px',
                      }}
                      required={true}
                      inputProps={{
                        style: { textAlign: 'center' },
                      }}
                      value={fav.currency === 0 ? 1 : fav.currency}
                      onChange={(e) => {
                        handleCurrencyChange(Number(e.target.value));
                      }}
                    >
                      {Object.entries(currencyDict).map(([key, value]) => (
                        <MenuItem key={key} value={parseInt(key)}>
                          <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap' }}>
                            <FlagWithProps code={value} />
                            {' ' + value}
                          </div>
                        </MenuItem>
                      ))}
                    </Select>
                  </Grid>
                ) : null}
              </Grid>
            </Collapse>
          </Grid>
          <Grid sx={{ width: '100%' }}>
            <Grid sx={{ width: '100%', display: 'flex', flexDirection: 'row' }}>
              <Grid sx={{ width: '80%' }}>
                <AutocompletePayments
                  paymentMethods={maker.paymentMethods}
                  paymentMethodsText={maker.paymentMethodsText}
                  setHasCustomPaymentMethod={setHasCustomPaymentMethod}
                  onAutocompleteChange={handlePaymentMethodChange}
                  optionsType={fav.mode}
                  error={maker.badPaymentMethod}
                  label={`${fav.mode === 'swap' ? t('Swap Destination(s)') : t('Fiat Payment Method(s)')} *`}
                  tooltipTitle={t(
                    fav.mode === 'swap'
                      ? t('Enter the destination of the Lightning swap')
                      : 'Enter your preferred fiat payment methods. Fast methods are highly recommended.',
                  )}
                  addNewButtonText={t('Add New')}
                  isFilter={false}
                  multiple={true}
                />
              </Grid>
              <Grid sx={{ width: '20%' }}>
                <Tooltip
                  placement='top'
                  enterTouchDelay={300}
                  enterDelay={700}
                  enterNextDelay={2000}
                  title={t('Add custom payment method')}
                >
                  <Button
                    color='inherit'
                    variant={hasCustomPaymentMethod ? 'contained' : 'outlined'}
                    fullWidth
                    sx={{
                      minHeight: '3.3em',
                      minWidth: 0,
                      padding: 0,
                      justifyContent: 'center',
                      fontWeight: 'normal',
                      textTransform: 'none',
                      backgroundColor: theme.palette.background.paper,
                      color: theme.palette.text.secondary,
                      borderColor: theme.palette.text.disabled,
                    }}
                    onClick={() => setAddNewPaymentMethodOpen(true)}
                  >
                    <DashboardCustomizeIcon
                      sx={{ width: '1em', height: '1em' }}
                      color={hasCustomPaymentMethod ? 'primary' : 'inherit'}
                    />
                  </Button>
                </Tooltip>
              </Grid>
            </Grid>
            {maker.badPaymentMethod && (
              <FormHelperText error={true}>
                {t('Must be shorter than 65 characters')}
              </FormHelperText>
            )}
          </Grid>

          {fav.mode === 'fiat' && (
            <Grid sx={{ width: '100%' }}>
              <Tooltip enterTouchDelay={0} title={t('Add geolocation for a face to face trade')}>
                <Button
                  size='large'
                  fullWidth={true}
                  color='inherit'
                  variant='outlined'
                  sx={{
                    justifyContent: 'flex-start',
                    fontWeight: 'normal',
                    textTransform: 'none',
                    backgroundColor: theme.palette.background.paper,
                    color: theme.palette.text.secondary,
                    borderColor: theme.palette.text.disabled,
                  }}
                  onClick={() => {
                    setOpenWorldmap(true);
                  }}
                >
                  {t('Face to Face Location')}
                  <Map style={{ paddingLeft: 5 }} />
                </Button>
              </Tooltip>
            </Grid>
          )}

          <Grid sx={{ width: '100%' }}>
            <TextField
              fullWidth
              error={maker.badPremiumText !== ''}
              helperText={maker.badPremiumText === '' ? null : maker.badPremiumText}
              label={`${t('Premium over Market (%)')} *`}
              type='number'
              value={maker.premium ?? ''}
              slotProps={{
                htmlInput: {
                  min: -100,
                  max: 999,
                  style: {
                    textAlign: 'center',
                    backgroundColor: theme.palette.background.paper,
                    borderRadius: '4px',
                  },
                },
              }}
              onChange={handlePremiumChange}
            />
          </Grid>
          <Collapse in={maker.advancedOptions} sx={{ width: '100%' }}>
            <Grid sx={{ width: '100%' }}>
              <Tooltip
                placement='top'
                enterTouchDelay={300}
                enterDelay={700}
                enterNextDelay={2000}
                title={t('You can add more details about your order.')}
              >
                <TextField
                  fullWidth
                  label={`${t('Description')}`}
                  value={maker.description ?? ''}
                  style={{ marginBottom: 8 }}
                  slotProps={{
                    htmlInput: {
                      style: {
                        textAlign: 'center',
                        backgroundColor: theme.palette.background.paper,
                        borderRadius: 4,
                      },
                    },
                  }}
                  onChange={handleDescriptionChange}
                />
              </Tooltip>
            </Grid>

            {maker.badDescription && (
              <FormHelperText error={true}>
                {t('Must be equal to or shorter than 240 characters')}
              </FormHelperText>
            )}

            <Grid sx={{ width: '100%' }}>
              <Tooltip
                placement='top'
                enterTouchDelay={300}
                enterDelay={700}
                enterNextDelay={2000}
                title={t(
                  'You can optionally set a password so that only the robots you share it with can take this order.',
                )}
              >
                <TextField
                  fullWidth
                  label={`${t('Password')}`}
                  type='password'
                  value={maker.password ?? ''}
                  style={{ marginBottom: 8 }}
                  slotProps={{
                    htmlInput: {
                      style: {
                        textAlign: 'center',
                        backgroundColor: theme.palette.background.paper,
                        borderRadius: 4,
                      },
                    },
                  }}
                  onChange={handlePasswordChange}
                />
              </Tooltip>
            </Grid>

            <Grid sx={{ width: '100%' }}>
              <LocalizationProvider dateAdapter={AdapterDateFns}>
                <MobileTimePicker
                  open={openPublicDuration}
                  onClose={() => setOpenPublicDuration(false)}
                  ampm={false}
                  localeText={{ toolbarTitle: t('Public order length') }}
                  openTo='hours'
                  views={['hours', 'minutes']}
                  slotProps={{
                    textField: {
                      fullWidth: true,
                      onClick: () => setOpenPublicDuration(true),
                      slotProps: {
                        input: {
                          style: {
                            backgroundColor: theme.palette.background.paper,
                            borderRadius: '4px',
                            marginBottom: 8,
                          },
                        },
                      },
                    },
                  }}
                  label={t('Public Duration (HH:mm)')}
                  value={maker.publicExpiryTime}
                  onChange={(value: unknown) => {
                    if (value instanceof Date) handleChangePublicDuration(value);
                  }}
                  minTime={new Date(0, 0, 0, 0, 10)}
                  maxTime={new Date(0, 0, 0, 23, 59)}
                />
              </LocalizationProvider>
            </Grid>

            <Grid sx={{ width: '100%' }}>
              <LocalizationProvider dateAdapter={AdapterDateFns}>
                <MobileTimePicker
                  ampm={false}
                  open={openEscrowTimer}
                  onClose={() => setOpenEscrowTimer(false)}
                  localeText={{ toolbarTitle: t('Escrow/invoice step length') }}
                  openTo='hours'
                  views={['hours', 'minutes']}
                  format='HH:mm'
                  slotProps={{
                    textField: {
                      fullWidth: true,
                      onClick: () => setOpenEscrowTimer(true),
                      slotProps: {
                        input: {
                          style: {
                            backgroundColor: theme.palette.background.paper,
                            borderRadius: '4px',
                            marginBottom: 8,
                          },
                        },
                      },
                    },
                  }}
                  label={t('Escrow/Invoice Timer (HH:mm)')}
                  value={maker.escrowExpiryTime}
                  onChange={(value: unknown) => {
                    if (value instanceof Date) handleChangeEscrowDuration(value);
                  }}
                  minTime={new Date(0, 0, 0, 1, 0)}
                  maxTime={new Date(0, 0, 0, 10, 0)}
                />
              </LocalizationProvider>
            </Grid>

            <Grid sx={{ width: '100%', marginBottom: '8px' }}>
              <Box
                sx={{
                  padding: '0.5em',
                  backgroundColor: 'background.paper',
                  border: '1px solid',
                  borderRadius: '4px',
                  borderColor: theme.palette.mode === 'dark' ? '#434343' : '#c4c4c4',
                  '&:hover': {
                    borderColor: theme.palette.mode === 'dark' ? '#ffffff' : '#2f2f2f',
                  },
                }}
              >
                <Grid
                  container
                  spacing={0.5}
                  sx={{ alignItems: 'center', flexDirection: 'column' }}
                >
                  <Grid
                    sx={{
                      width: '100%',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      flexWrap: 'wrap',
                    }}
                  >
                    <Tooltip
                      enterDelay={800}
                      enterTouchDelay={0}
                      placement='top'
                      title={t('Set the skin-in-the-game, increase for higher safety assurance')}
                    >
                      <Typography
                        variant='caption'
                        sx={{
                          color: 'text.secondary',
                          display: 'flex',
                          flexWrap: 'wrap',
                        }}
                      >
                        {t('Fidelity Bond Size')} <Lock sx={{ height: '0.8em', width: '0.8em' }} />
                      </Typography>
                    </Tooltip>
                  </Grid>
                  <Grid sx={{ width: 'calc(100% - 2em)' }}>
                    <Slider
                      sx={{ width: '100%', align: 'center' }}
                      aria-label='Bond Size (%)'
                      defaultValue={3}
                      value={maker.bondSize}
                      valueLabelDisplay='auto'
                      valueLabelFormat={(x: number) => x + '%'}
                      step={0.25}
                      marks={[
                        { value: 2, label: '2%' },
                        { value: 5, label: '5%' },
                        { value: 10, label: '10%' },
                        { value: 15, label: '15%' },
                      ]}
                      min={2}
                      max={15}
                      onChange={(_e, newValue) => {
                        setMaker({
                          ...maker,
                          bondSize: Array.isArray(newValue) ? newValue[0] : newValue,
                        });
                      }}
                    />
                  </Grid>
                </Grid>
              </Box>
            </Grid>
          </Collapse>
        </Grid>
      </Collapse>

      <SelectCoordinator
        coordinatorAlias={maker.coordinator}
        setCoordinatorAlias={(coordinatorAlias) => {
          setMaker((maker) => {
            return { ...maker, coordinator: coordinatorAlias };
          });
        }}
      />

      <Grid container sx={{ alignItems: 'center', flexDirection: 'column' }}>
        <Grid sx={{ marginBottom: '8px', marginTop: '8px' }}>
          <SummaryText />
        </Grid>

        <Grid>
          <Grid
            container
            direction='row'
            spacing={1}
            sx={{ alignItems: 'center', justifyItems: 'center' }}
          >
            <Grid>
              {/* conditions to disable the make button */}
              {disableSubmit ? (
                <Tooltip enterTouchDelay={0} title={getDisabledMessage()}>
                  <div>
                    <Button disabled color='primary' variant='contained' size='large'>
                      {t(submitButtonLabel)}
                    </Button>
                  </div>
                </Tooltip>
              ) : (
                <LoadingButton
                  loading={submittingRequest}
                  color='primary'
                  size='large'
                  variant='contained'
                  onClick={() => {
                    if (disableRequest) {
                      onSubmit();
                    } else if (garage.getSlot()?.hashId) {
                      setOpenStoreToken(true);
                    } else {
                      setOpenNoRobot(true);
                    }
                  }}
                >
                  {t(submitButtonLabel)}
                </LoadingButton>
              )}
            </Grid>
            {collapseAll ? (
              <Grid>
                <Collapse in={collapseAll} orientation='vertical'>
                  <IconButton onClick={onReset}>
                    <Tooltip
                      placement='top'
                      enterTouchDelay={500}
                      enterDelay={700}
                      enterNextDelay={2000}
                      title={t('Edit order')}
                    >
                      <Edit sx={{ width: '1.5em', height: '1.5em' }} />
                    </Tooltip>
                  </IconButton>
                </Collapse>
              </Grid>
            ) : null}
          </Grid>
        </Grid>

        <Grid>
          <Typography align='center' component='h2' variant='subtitle2' color='secondary'>
            {badRequest}
          </Typography>
        </Grid>

        <Tooltip
          placement='top'
          enterTouchDelay={0}
          enterDelay={1000}
          enterNextDelay={2000}
          title={t("Your order's current exchange rate. Rate will move with the market.")}
        >
          {currentPrice ? (
            <Typography align='center' variant='caption' color='text.secondary'>
              {`${t('Order current rate:')} ${currentPrice ? currencyFormatter.format(currentPrice) : '-'} ${currencyCode}/BTC`}
            </Typography>
          ) : (
            <Typography
              align='center'
              variant='caption'
              color='text.secondary'
              sx={{ display: 'flex', flexDirection: 'row', whiteSpace: 'nowrap', gap: '0.3em' }}
            >
              {t('Order current rate:')}
              <Skeleton width='4.5em' />
              {`${currencyCode}/BTC`}
            </Typography>
          )}
        </Tooltip>
      </Grid>
      <AddNewPaymentMethodDialog
        open={addNewPaymentMethodOpen}
        onClose={() => setAddNewPaymentMethodOpen(false)}
        onConfirm={handleAddNewPaymentMethod}
      />
    </Box>
  );
};

export default MakerForm;
