/**
  ******************************************************************************
  * @file    main.c
  * @author  MCD Application Team
  * @modified Luke Parkin, Arm Ltd — added IPCC wake signalling and shared memory telemetry
  * @brief   Main program body
  ******************************************************************************
  * @attention
  *
  * Copyright (c) 2022 STMicroelectronics.
  * All rights reserved.
  *
  * This software is licensed under terms that can be found in the LICENSE file
  * in the root directory of this software component.
  * If no LICENSE file comes with this software, it is provided AS-IS.
  *
  ******************************************************************************
  */

/* Includes ------------------------------------------------------------------*/
#include "main.h"

/** @addtogroup STM32MP2xx_HAL_Examples
  * @{
  */

/** @addtogroup Templates
  * @{
  */
/* Global variables ---------------------------------------------------------*/
COM_InitTypeDef COM_Init;
extern uint32_t __IPC_SHM_region_start__;  /* defined by linker script */
extern uint32_t __IPC_SHM_region_length__;    /* defined by linker script */
/* Private typedef -----------------------------------------------------------*/
/* Private define ------------------------------------------------------------*/
IPCC_HandleTypeDef hipcc1;
static char *ipc_shm_addr;
static char *ipc_cmd_addr;
static uint8_t ipc_shm_size;
static uint8_t uart_ready = 0;
static volatile uint32_t *ipc_hb_addr;
static volatile uint32_t *ipc_last_delay_addr;
static volatile uint32_t *ipc_rx_count_addr;
static volatile uint32_t *ipc_wa_exti9_count_addr;
static volatile uint32_t *ipc_wa_cpu1_sev_count_addr;
static volatile uint32_t *ipc_wa_lptim4_irq_count_addr;
static volatile uint32_t *ipc_wake_notify_tx_count_addr;
/* Private variables ---------------------------------------------------------*/
uint32_t count = 0;
static volatile uint32_t delay_s = 5; /* 5s */
static volatile uint32_t wakeup = 0;
/* Private function prototypes -----------------------------------------------*/
void MX_IPCC_Init();
void MX_IPCC_DeInit();
void IPCC_channel1_callback(IPCC_HandleTypeDef * hipcc, uint32_t ChannelIndex, IPCC_CHANNELDirTypeDef ChannelDir);

/* Minimal UART helpers to avoid pulling in printf/sscanf from libc ----------*/

static void uart_puts(const char *s)
{
  if (uart_ready == 0U)
  {
    return;
  }
  HAL_UART_Transmit(&hcom_uart[COM_CM0PLUS], (uint8_t *)s, (uint16_t)strlen(s), HAL_MAX_DELAY);
}

/* Write a uint32 as decimal into buf (must be at least 11 bytes). Returns pointer to start. */
static char *u32_to_dec(uint32_t n, char *buf)
{
  buf[10] = '\0';
  int i = 9;
  if (n == 0) { buf[i--] = '0'; }
  while (n > 0) { buf[i--] = '0' + (n % 10); n /= 10; }
  return buf + i + 1;
}

/* Parse a decimal string at s, write result to *out. Returns 1 on success. */
static int parse_u32(const char *s, uint32_t *out)
{
  if (!s || *s == '\0') return 0;
  uint32_t val = 0;
  while (*s >= '0' && *s <= '9') { val = val * 10 + (*s++ - '0'); }
  *out = val;
  return 1;
}

/**
  * @brief  Main program
  * @retval None
  */
int main(void)
{
  char buf[11];

  /* Low Power Workaround Initialization:
   *
   * The M0+ microcontroller may crash when power domains D1 or D2 enter or exit
   * low power states (Standby 1 and LPLV-Stop 2).
   * To prevent this issue, the M0+ is placed in a Wait For Interrupt (WFI)
   * state for less than 800 us during the transitions of D1/D2 into or out of
   * low power states.
   *
   * Requirement: The main CPU (either CPU1 or CPU2) must send an interrupt just
   * before entering low power using EXTI2 (line 59 for CPU2 and line 60 for
   * CPU1) to trigger the workaround.
   */
  lowpower_wa_Init();
  HAL_Init();

  if(ResMgr_Request(RESMGR_RESOURCE_RIFSC, STM32MP25_RIFSC_LPUART1_ID) == RESMGR_STATUS_ACCESS_OK)
  {
    COM_Init.BaudRate                = 115200;
    COM_Init.WordLength              = UART_WORDLENGTH_8B;
    COM_Init.StopBits                = UART_STOPBITS_1;
    COM_Init.Parity                  = UART_PARITY_NONE;
    COM_Init.HwFlowCtl               = UART_HWCONTROL_NONE;
    if (BSP_COM_Init(COM_CM0PLUS, &COM_Init) == BSP_ERROR_NONE)
    {
      BSP_COM_SelectLogPort(COM_CM0PLUS);
      uart_ready = 1U;
    }
  }

  uart_puts("\n\r**** CM0PLUS Example application ****\r\n");

  /* IPCC initialization */
  MX_IPCC_Init();

  /* Add your CM0PLUS application code here */
  while (1)
  {
    if (ipc_hb_addr != NULL)
    {
      *ipc_hb_addr = count;
    }
    if (ipc_wa_exti9_count_addr != NULL)
    {
      *ipc_wa_exti9_count_addr = g_wa_exti2_line9_count;
    }
    if (ipc_wa_cpu1_sev_count_addr != NULL)
    {
      *ipc_wa_cpu1_sev_count_addr = g_wa_cpu1_sev_count;
    }
    if (ipc_wa_lptim4_irq_count_addr != NULL)
    {
      *ipc_wa_lptim4_irq_count_addr = g_wa_lptim4_irq_count;
    }
    count++;
    uart_puts("("); uart_puts(u32_to_dec(count, buf)); uart_puts(") Hello from CM0+ \n\r");

    if (wakeup)
    {
      wakeup = 0;
      uart_puts("("); uart_puts(u32_to_dec(count, buf)); uart_puts(") A35 wakeup request in ");
      uart_puts(u32_to_dec(delay_s, buf)); uart_puts("s\n\r");

      HAL_Delay(1000*delay_s);

      uart_puts("("); uart_puts(u32_to_dec(count, buf)); uart_puts(") Send A35 wakeup request\n\r");

      for (uint32_t notify_attempt = 1; notify_attempt <= 3; notify_attempt++)
      {
        uart_puts("("); uart_puts(u32_to_dec(count, buf));
        uart_puts(") Wake notify attempt "); uart_puts(u32_to_dec(notify_attempt, buf)); uart_puts("\n\r");

        HAL_IPCC_NotifyCPU(&hipcc1, IPCC_CHANNEL_1, IPCC_CHANNEL_DIR_TX);
        if (ipc_wake_notify_tx_count_addr != NULL)
        {
          *ipc_wake_notify_tx_count_addr = *ipc_wake_notify_tx_count_addr + 1U;
        }

        if (notify_attempt < 3)
        {
          HAL_Delay(250);
        }
      }

      uart_puts("("); uart_puts(u32_to_dec(count, buf)); uart_puts(") A35 wakeup request done !\n\r");
    }
    HAL_Delay(2000);
  }
}

/**
  * @brief IPPC Initialization Function
  * @param  None
  * @retval None
  */
void MX_IPCC_Init(void)
{
  hipcc1.Instance = IPCC2;
  if (HAL_IPCC_Init(&hipcc1) != HAL_OK)
  {
     Error_Handler();
  }
  /* IPCC interrupt Init */
  HAL_NVIC_SetPriority(IPCC2_RX_IRQn, DEFAULT_IRQ_PRIO, 0);
  HAL_NVIC_EnableIRQ(IPCC2_RX_IRQn);

  if (HAL_IPCC_ActivateNotification(&hipcc1, IPCC_CHANNEL_1, IPCC_CHANNEL_DIR_RX,
      IPCC_channel1_callback) != HAL_OK) {
    Error_Handler();
  }

  ipc_shm_addr = (char *)(&__IPC_SHM_region_start__);
  ipc_cmd_addr = (char *)((uintptr_t)ipc_shm_addr + 0x200U);
  ipc_shm_size = (uint8_t)(__IPC_SHM_region_length__);
  /* Shared memory telemetry for Linux-side checks. */
  ipc_hb_addr = (volatile uint32_t *)((uintptr_t)ipc_shm_addr + 0x100U);
  ipc_last_delay_addr = (volatile uint32_t *)((uintptr_t)ipc_shm_addr + 0x104U);
  ipc_rx_count_addr = (volatile uint32_t *)((uintptr_t)ipc_shm_addr + 0x108U);
  ipc_wa_exti9_count_addr = (volatile uint32_t *)((uintptr_t)ipc_shm_addr + 0x10CU);
  ipc_wa_cpu1_sev_count_addr = (volatile uint32_t *)((uintptr_t)ipc_shm_addr + 0x110U);
  ipc_wa_lptim4_irq_count_addr = (volatile uint32_t *)((uintptr_t)ipc_shm_addr + 0x114U);
  ipc_wake_notify_tx_count_addr = (volatile uint32_t *)((uintptr_t)ipc_shm_addr + 0x118U);
  *ipc_hb_addr = 0U;
  *ipc_last_delay_addr = 0U;
  *ipc_rx_count_addr = 0U;
  *ipc_wa_exti9_count_addr = 0U;
  *ipc_wa_cpu1_sev_count_addr = 0U;
  *ipc_wa_lptim4_irq_count_addr = 0U;
  *ipc_wake_notify_tx_count_addr = 0U;
}

void MX_IPCC_DeInit(void)
{
  if (HAL_IPCC_DeActivateNotification(&hipcc1, IPCC_CHANNEL_1, IPCC_CHANNEL_DIR_RX) != HAL_OK) {
    Error_Handler();
  }
  HAL_NVIC_DisableIRQ(IPCC2_RX_IRQn);

  hipcc1.Instance = IPCC2;
  if (HAL_IPCC_DeInit(&hipcc1) != HAL_OK)
  {
    Error_Handler();
  }
}

/* Callback from IPCC Interrupt Handler: Master Processor informs that there are some free buffers */
void IPCC_channel1_callback(IPCC_HandleTypeDef * hipcc,
         uint32_t ChannelIndex, IPCC_CHANNELDirTypeDef ChannelDir)
{
  HAL_IPCC_NotifyCPU(hipcc, IPCC_CHANNEL_1, IPCC_CHANNEL_DIR_RX);

  /* Read delay value from shared memory */
  parse_u32(ipc_cmd_addr, &delay_s);
  if (ipc_last_delay_addr != NULL)
  {
    *ipc_last_delay_addr = delay_s;
  }
  if (ipc_rx_count_addr != NULL)
  {
    *ipc_rx_count_addr = *ipc_rx_count_addr + 1U;
  }

  if (delay_s > 0) {
    wakeup = 1;
  }
}

/**
  * @brief  This function is executed in case of error occurrence.
  * @param  None
  * @retval None
  */
void Error_Handler(void)
{
  uart_puts("Error_Handler\n\r");
  while(1)
  {
  }
}

#ifdef  USE_FULL_ASSERT
void assert_failed(uint8_t *file, uint32_t line)
{
  while (1) {}
}
#endif

/**
  * @}
  */

/**
  * @}
  */
