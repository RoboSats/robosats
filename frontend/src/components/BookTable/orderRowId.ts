import { type PublicOrder } from '../../models';

export const orderRowId = ({
  coordinatorShortAlias,
  id,
}: Pick<PublicOrder, 'coordinatorShortAlias' | 'id'>): string =>
  `${String(coordinatorShortAlias)}/${id}`;
