import React, { useEffect, useState, useContext } from 'react';
import {
  ResponsiveLine,
  type LineSeries,
  type PointTooltipProps,
  type Point,
  type LineCustomSvgLayerProps,
  type LineSvgLayer,
  type PointOrSliceMouseHandler,
  type AllowedValue,
} from '@nivo/line';
import {
  Box,
  CircularProgress,
  Grid,
  IconButton,
  MenuItem,
  Paper,
  Select,
  useTheme,
} from '@mui/material';
import AddCircleOutlineIcon from '@mui/icons-material/AddCircleOutlined';
import RemoveCircleOutlineIcon from '@mui/icons-material/RemoveCircleOutlined';
import { useTranslation } from 'react-i18next';
import { type PublicOrder } from '../../../models';
import { matchMedian } from '../../../utils';
import currencyDict from '../../../utils/currencies';
import getNivoScheme from '../NivoScheme';
import OrderTooltip from '../helpers/OrderTooltip';
import { type UseAppStoreType, AppContext } from '../../../contexts/AppContext';
import {
  FederationContext,
  type UseFederationStoreType,
} from '../../../contexts/FederationContext';

interface DepthChartProps {
  maxWidth?: number;
  maxHeight?: number;
  elevation?: number;
  onOrderClicked?: (id: number, shortAlias: string) => void;
  fillContainer?: boolean;
}

const DepthChart: React.FC<DepthChartProps> = ({
  maxWidth = 10,
  maxHeight = 10,
  elevation = 6,
  onOrderClicked = () => null,
  fillContainer = false,
}) => {
  const { fav } = useContext<UseAppStoreType>(AppContext);
  const { federation } = useContext<UseFederationStoreType>(FederationContext);
  const { federationUpdatedAt } = useContext<UseAppStoreType>(AppContext);
  const { t } = useTranslation();
  const theme = useTheme();

  const height = maxHeight < 10 ? 10 : maxHeight;
  const width = maxWidth < 10 ? 10 : maxWidth > 72.8 ? 72.8 : maxWidth;

  const [enrichedOrders, setEnrichedOrders] = useState<PublicOrder[]>([]);
  const [series, setSeries] = useState<LineSeries[]>([]);
  const [rangeSteps, setRangeSteps] = useState<number>(8);
  const [xRange, setXRange] = useState<number>(8);
  const [xType, setXType] = useState<string>('premium');
  const [currencyCode, setCurrencyCode] = useState<number>(0);
  const [coordinatorFilter, setCoordinatorFilter] = useState<string>('all');
  const [center, setCenter] = useState<number>();

  useEffect(() => {
    setCurrencyCode(fav.currency); // as selected in BookControl
    setCoordinatorFilter(fav.coordinator);
  }, [fav.currency, fav.coordinator]);

  useEffect(() => {
    if (Object.values(federation.book).length > 0) {
      const enriched = Object.values(federation.book).map((order) => {
        if (order?.currency) {
          const limits = federation.getLimits();

          const originalPrice =
            (limits[order.currency]?.price ?? 0) * (1 + parseFloat(order.premium) / 100);
          const currencyPrice =
            (limits[currencyCode || 1]?.price ?? 0) * (1 + parseFloat(order.premium) / 100);

          const originalAmount =
            order.has_range && order.max_amount
              ? parseFloat(order.max_amount)
              : parseFloat(order.amount);
          const currencyAmount = (currencyPrice * originalAmount) / originalPrice;

          order.base_price = currencyPrice;
          order.satoshis_now = (100000000 * currencyAmount) / currencyPrice;
        }
        return order;
      });
      setEnrichedOrders(enriched.filter((o): o is PublicOrder => o != null));
    } else {
      setEnrichedOrders([]);
    }
  }, [federationUpdatedAt, currencyCode, coordinatorFilter]);

  useEffect(() => {
    if (enrichedOrders.length > 0) {
      generateSeries();
    } else {
      setSeries([]);
    }
  }, [enrichedOrders, xRange]);

  useEffect(() => {
    if (xType === 'base_price') {
      const prices: number[] = enrichedOrders.map((order) => order?.base_price ?? 0);

      const medianValue = ~~matchMedian(prices);
      const maxValue = prices.sort((a, b) => b - a).slice(0, 1)[0] ?? 0;
      const maxRange = maxValue - medianValue;
      const rangeSteps = maxRange / 10;

      setCenter(medianValue);
      setXRange(maxRange);
      setRangeSteps(rangeSteps);
    } else {
      if (federation.exchange.info?.last_day_nonkyc_btc_premium === undefined) {
        const premiums: number[] = enrichedOrders.map((order) => parseFloat(order?.premium ?? '0'));
        setCenter(~~matchMedian(premiums));
      } else {
        setCenter(federation.exchange.info?.last_day_nonkyc_btc_premium);
      }
      setXRange(8);
      setRangeSteps(0.5);
    }
  }, [enrichedOrders, xType, federationUpdatedAt, currencyCode, coordinatorFilter]);

  const generateSeries: () => void = () => {
    const sortedOrders: PublicOrder[] =
      xType === 'base_price'
        ? enrichedOrders
            .filter(
              (order: PublicOrder | null) => currencyCode === 0 || order?.currency === currencyCode,
            )
            .filter(
              (order: PublicOrder | null) =>
                coordinatorFilter === 'any' ||
                (coordinatorFilter === 'robosats' && order?.federated) ||
                order?.coordinatorShortAlias === coordinatorFilter,
            )
            .sort(
              (order1: PublicOrder | null, order2: PublicOrder | null) =>
                (order1?.base_price ?? 0) - (order2?.base_price ?? 0),
            )
        : enrichedOrders
            .filter(
              (order: PublicOrder | null) => currencyCode === 0 || order?.currency === currencyCode,
            )
            .filter(
              (order: PublicOrder | null) =>
                coordinatorFilter === 'any' ||
                (coordinatorFilter === 'robosats' && order?.federated) ||
                order?.coordinatorShortAlias === coordinatorFilter,
            )
            .sort(
              (order1: PublicOrder | null, order2: PublicOrder | null) =>
                parseFloat(order1?.premium ?? '0') - parseFloat(order2?.premium ?? '0'),
            );

    const sortedBuyOrders: PublicOrder[] = sortedOrders
      .filter((order) => order?.type === 0)
      .reverse();
    const sortedSellOrders: PublicOrder[] = sortedOrders.filter((order) => order?.type === 1);

    const buySerie: Record<string, unknown>[] = generateSerie(sortedBuyOrders);
    const sellSerie: Record<string, unknown>[] = generateSerie(sortedSellOrders);

    const maxX: number = (center ?? 0) + xRange;
    const minX: number = (center ?? 0) - xRange;

    setSeries([
      {
        id: 'buy',
        data: closeSerie(buySerie, maxX, minX) as { x: AllowedValue; y: AllowedValue }[],
      },
      {
        id: 'sell',
        data: closeSerie(sellSerie, minX, maxX) as { x: AllowedValue; y: AllowedValue }[],
      },
    ]);
  };

  const generateSerie = (orders: PublicOrder[]): Record<string, unknown>[] => {
    if (center === undefined) {
      return [];
    }

    let sumOrders: number = 0;
    let serie: Record<string, unknown>[] = [];
    orders.forEach((order) => {
      const lastSumOrders = sumOrders;

      sumOrders += (order.satoshis_now ?? 0) / 100000000;
      const datum: Record<string, unknown>[] = [
        {
          // Vertical Line
          x: xType === 'base_price' ? order.base_price : order.premium,
          y: lastSumOrders,
        },
        {
          // PublicOrder Point
          x: xType === 'base_price' ? order.base_price : order.premium,
          y: sumOrders,
          order,
        },
      ];

      serie = [...serie, ...datum];
    });
    const inlineSerie = serie.filter((datum: Record<string, unknown>) => {
      return Number(datum.x) > center - xRange && Number(datum.x) < center + xRange;
    });

    return inlineSerie;
  };

  const closeSerie = (
    serie: Record<string, unknown>[],
    limitBottom: number,
    limitTop: number,
  ): Record<string, unknown>[] => {
    if (serie.length === 0) {
      return [];
    }

    // If the bottom is not 0, exdens the horizontal bottom line
    if (serie[0].y !== 0) {
      const startingPoint: Record<string, unknown> = {
        x: limitBottom,
        y: serie[0].y,
      };
      serie.unshift(startingPoint);
    }

    // exdens the horizontal top line
    const endingPoint: Record<string, unknown> = {
      x: limitTop,
      y: serie[serie.length - 1].y,
    };

    return [...serie, endingPoint];
  };

  const centerLine: React.FC<LineCustomSvgLayerProps<LineSeries>> = (props) => {
    const pathD = props.lineGenerator([
      { y: 0, x: props.xScale(center ?? 0) },
      { y: props.innerHeight, x: props.xScale(center ?? 0) },
    ]);
    return (
      <path
        key='center-line'
        d={pathD ?? undefined}
        fill='none'
        stroke={getNivoScheme(theme).markers?.lineColor}
        strokeWidth={getNivoScheme(theme).markers?.lineStrokeWidth}
      />
    );
  };

  const generateTooltip: React.FunctionComponent<PointTooltipProps<LineSeries>> = (
    pointTooltip: PointTooltipProps<LineSeries>,
  ) => {
    const order: PublicOrder = (pointTooltip.point.data as Record<string, unknown>)
      .order as PublicOrder;
    return <OrderTooltip order={order} />;
  };

  const formatAxisX = (value: number): string => {
    if (xType === 'base_price') {
      let formatted = value;
      if (value > 1000000) {
        formatted = formatted / 1000000;
        return `${formatted}M`;
      } else if (value > 1000) {
        formatted = formatted / 1000;
        return `${formatted}K`;
      } else {
        return value.toString();
      }
    } else {
      return `${value}%`;
    }
  };
  const formatAxisY = (value: number): string => `${value}`;
  const handleOnClick: PointOrSliceMouseHandler<LineSeries> = (pointOrSlice): void => {
    if ('data' in pointOrSlice) {
      const point = pointOrSlice as Point<LineSeries>;
      const data = point.data as Record<string, unknown>;
      const order = data.order as PublicOrder | undefined;
      onOrderClicked(order?.id ?? 0, order?.coordinatorShortAlias ?? '');
    }
  };

  const em = theme.typography.fontSize;
  const containerStyle = fillContainer
    ? ({
        width: '100%',
        height: '100%',
        overflow: 'hidden',
        display: 'flex',
        flexDirection: 'column',
      } as const)
    : ({
        width: `${width}em`,
        height: `${height}em`,
        overflow: 'auto',
        display: 'flex',
        flexDirection: 'column',
      } as const);

  return (
    <Paper elevation={elevation} style={containerStyle}>
      <Paper
        variant='outlined'
        style={{
          width: '100%',
          height: `100%`,
          justifyContent: 'center',
        }}
      >
        {center === undefined || enrichedOrders.length < 1 ? (
          <div
            style={{
              display: 'flex',
              justifyContent: 'center',
              paddingTop: fillContainer ? '20%' : `${height / 2}em`,
            }}
          >
            <CircularProgress />
          </div>
        ) : (
          <Grid
            container

            sx={{
              height: '100%',
              flexWrap: 'nowrap',
              alignItems: 'center',
              flexDirection: 'column',
            }}
          >
            <Grid
              container
              direction='row'

              style={{ width: '100%', flexShrink: 0 }}
              sx={{ alignItems: 'center', justifyContent: 'space-between' }}
            >
              <Grid container style={{ paddingLeft: '1em', paddingTop: 3 }}>
                <b>{t('Chart')}</b>
              </Grid>
              <Grid container style={{ paddingLeft: '1em' }}>
                <Select
                  variant='standard'
                  value={xType}
                  onChange={(e) => {
                    setXType(e.target.value);
                  }}
                >
                  <MenuItem value={'premium'}>
                    <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap' }}>
                      {t('Premium')}
                    </div>
                  </MenuItem>
                  <MenuItem value={'base_price'}>
                    <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap' }}>
                      {t('Price')}
                    </div>
                  </MenuItem>
                </Select>
              </Grid>
              <Grid container sx={{ alignItems: 'center', justifyContent: 'center' }}>
                <Grid>
                  <IconButton
                    onClick={() => {
                      setXRange(xRange + rangeSteps);
                    }}
                  >
                    <RemoveCircleOutlineIcon />
                  </IconButton>
                </Grid>
                <Grid>
                  <Box sx={{ justifyContent: 'center' }}>
                    {xType === 'base_price'
                      ? `${center} ${String(currencyDict[String(currencyCode || 1)])}`
                      : `${String(center.toPrecision(3))}%`}
                  </Box>
                </Grid>
                <Grid>
                  <IconButton
                    onClick={() => {
                      setXRange(xRange - rangeSteps);
                    }}
                    disabled={xRange <= 1}
                  >
                    <AddCircleOutlineIcon />
                  </IconButton>
                </Grid>
              </Grid>
            </Grid>
            <Grid
              container
              style={{
                height: fillContainer ? '100%' : `${height * 0.9}em`,
                width: '100%',
                padding: '1em',
                flexGrow: 1,
                minHeight: 0,
              }}
            >
              <ResponsiveLine
                data={series}
                enableArea={true}
                useMesh={true}
                animate={false}
                crosshairType='cross'
                tooltip={generateTooltip}
                onClick={handleOnClick}
                axisLeft={{
                  tickSize: 5,
                  format: formatAxisY,
                  legend: 'BTC',
                  legendOffset: -42,
                  legendPosition: 'middle',
                }}
                axisBottom={{
                  tickSize: 5,
                  tickRotation:
                    xType === 'base_price' ? (width < 40 ? 45 : 0) : width < 25 ? 45 : 0,
                  format: formatAxisX,
                }}
                margin={{
                  left: 3.5 * em,
                  right: 0.714 * em,
                  bottom:
                    xType === 'base_price'
                      ? width < 40
                        ? 2.7 * em
                        : 1.78 * em
                      : width < 25
                        ? 2.7 * em
                        : 1.78 * em,
                  top: 0.714 * em,
                }}
                xFormat={(value) => Number(value).toFixed(0)}
                lineWidth={3}
                theme={getNivoScheme(theme)}
                colors={[theme.palette.secondary.main, theme.palette.primary.main]}
                xScale={{
                  type: 'linear',
                  min: center - xRange,
                  max: center + xRange,
                }}
                layers={[
                  'axes',
                  'areas',
                  'crosshair',
                  'lines',
                  centerLine as LineSvgLayer<LineSeries>,
                  'slices',
                  'mesh',
                ]}
              />
            </Grid>
          </Grid>
        )}
      </Paper>
    </Paper>
  );
};

export default DepthChart;
