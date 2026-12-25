import { coordinatorPagination } from '../pagination';

describe('coordinator list pagination', () => {
  it.each([0, 5, 9, 10, 100])('keeps all %i coordinators on one scrollable page', (count) => {
    const { initialState, hideFooter } = coordinatorPagination(count);
    const { page, pageSize } = initialState.pagination.paginationModel;

    expect(page).toBe(0);
    expect(pageSize).toBeGreaterThanOrEqual(count);
    expect(pageSize).toBeLessThanOrEqual(100);
    expect(hideFooter).toBe(true);
  });

  it('exposes page controls when the community grid cannot fit all rows on one page', () => {
    const options = coordinatorPagination(101);

    expect(options.hideFooter).toBe(false);
    expect(options.pageSizeOptions).toEqual([100]);
    expect(options).not.toHaveProperty('paginationModel');
  });
});
