const pageSize = 100;

export const coordinatorPagination = (rowCount: number) => ({
  initialState: { pagination: { paginationModel: { page: 0, pageSize } } },
  pageSizeOptions: [pageSize],
  hideFooter: rowCount <= pageSize,
});
